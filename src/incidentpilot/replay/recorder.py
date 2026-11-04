"""Incident recorder: when a live incident closes, saves a Prometheus TSDB snapshot, the
raw webhook payloads with arrival times, the allowlisted service logs for the incident
window, the agent's incident records, and the fault manifest entry under
recordings/{incident_id}/."""

import base64
import io
import json
import logging
import math
import shutil
import tarfile
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from incidentpilot.common.audit import get_incident, list_webhooks
from incidentpilot.eval.manifest import FaultManifestEntry
from incidentpilot.tools.logs import parse_line_timestamp

logger = logging.getLogger(__name__)

# ============= Constants =============

SNAPSHOT_TIMEOUT_SECONDS = 120.0
RECORDING_FORMAT_VERSION = 1


# ============= Snapshot =============


def take_snapshot(prometheus_url: str) -> str:
    """
    Ask Prometheus for a TSDB snapshot including the head block.

    Parameters
    ----------
    prometheus_url : str
        Live Prometheus base URL; needs `--web.enable-admin-api`.

    Returns
    -------
    snapshot_name : str
        Directory name under `/prometheus/snapshots` inside the container.
    """
    response = httpx.post(
        f"{prometheus_url}/api/v1/admin/tsdb/snapshot",
        params={"skip_head": "false"},
        timeout=SNAPSHOT_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()["data"]["name"]


def copy_snapshot_from_container(container, snapshot_name: str, destination: Path) -> None:
    """
    Copy a snapshot directory out of the Prometheus container, then delete it there.

    Parameters
    ----------
    container : docker.models.containers.Container
        Live Prometheus container.
    snapshot_name : str
        Snapshot directory name.
    destination : Path
        Local directory that receives the TSDB blocks.
    """
    source_path = f"/prometheus/snapshots/{snapshot_name}"
    stream, _ = container.get_archive(source_path)
    extract_snapshot_archive(b"".join(stream), destination)
    container.exec_run(["rm", "-rf", source_path])


def extract_snapshot_archive(data: bytes, destination: Path) -> None:
    """
    Extract a snapshot tar archive, dropping its top-level directory.

    Parameters
    ----------
    data : bytes
        Tar archive whose members start with the snapshot directory name.
    destination : Path
        Local directory that receives the TSDB blocks.
    """
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive.getmembers():
            relative_name = member.name.split("/", 1)[1] if "/" in member.name else ""
            if not relative_name or member.issym() or member.islnk() or ".." in relative_name:
                continue
            member.name = relative_name
            archive.extract(member, destination, filter="data")


def read_pod_output(response) -> str:
    """Read everything a streamed pod exec writes to stdout, until the stream closes."""
    chunks_list: list[str] = []
    while response.is_open():
        response.update(timeout=5)
        if response.peek_stdout():
            chunks_list.append(response.read_stdout())
    if response.peek_stdout():
        chunks_list.append(response.read_stdout())
    response.close()
    return "".join(chunks_list)


def copy_snapshot_from_pod(
    core_api,
    namespace: str,
    pod: str,
    container: str,
    snapshot_name: str,
    destination: Path,
    exec_fn=None,
) -> None:
    """
    Copy a snapshot directory out of the Prometheus pod, then delete it there.

    Parameters
    ----------
    core_api : kubernetes.client.CoreV1Api
        Client used for pod exec.
    namespace : str
        Namespace of the Prometheus pod.
    pod : str
        Prometheus pod name.
    container : str
        Container running Prometheus.
    snapshot_name : str
        Snapshot directory name.
    destination : Path
        Local directory that receives the TSDB blocks.
    exec_fn : Callable | None
        `kubernetes.stream.stream`, injectable for tests.
    """
    if exec_fn is None:
        from kubernetes.stream import stream as kube_stream

        exec_fn = kube_stream

    def run(command: str) -> str:
        response = exec_fn(
            core_api.connect_get_namespaced_pod_exec,
            pod,
            namespace,
            container=container,
            command=["/bin/sh", "-c", command],
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
            _preload_content=False,
        )
        return read_pod_output(response)

    # exec streams are text, so the binary archive travels base64-encoded
    encoded = run(f"tar cf - -C /prometheus/snapshots {snapshot_name} | base64")
    extract_snapshot_archive(base64.b64decode(encoded), destination)
    run(f"rm -rf /prometheus/snapshots/{snapshot_name}")


# ============= Logs =============


def copy_log_window(
    source_dir: Path,
    destination_dir: Path,
    services_list: list[str],
    start: datetime,
    end: datetime,
) -> dict[str, int]:
    """
    Copy log lines whose timestamp falls inside a window.

    Parameters
    ----------
    source_dir : Path
        Live sandbox log directory.
    destination_dir : Path
        Recording log directory.
    services_list : list[str]
        Allowlisted services to copy.
    start : datetime
        Inclusive lower bound (aware).
    end : datetime
        Inclusive upper bound (aware).

    Returns
    -------
    line_counts : dict[str, int]
        Lines copied per service.
    """
    destination_dir.mkdir(parents=True, exist_ok=True)
    line_counts: dict[str, int] = {}
    for service in services_list:
        source_path = source_dir / f"{service}.jsonl"
        kept_list: list[str] = []
        if source_path.exists():
            with source_path.open() as source_file:
                for raw_line in source_file:
                    try:
                        line_dict = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    timestamp = (
                        parse_line_timestamp(line_dict) if isinstance(line_dict, dict) else None
                    )
                    if timestamp is not None and start <= timestamp <= end:
                        kept_list.append(raw_line.rstrip("\n"))
        (destination_dir / f"{service}.jsonl").write_text(
            "".join(line + "\n" for line in kept_list)
        )
        line_counts[service] = len(kept_list)
    return line_counts


# ============= Recorder =============


class IncidentRecorder:
    """Writes one recording directory per closed incident."""

    def __init__(
        self,
        prometheus_url: str,
        prometheus_container,
        db_path: Path,
        sandbox_log_dir: Path,
        recordings_dir: Path,
        log_services_list: list[str],
        log_lookback_minutes: int,
        snapshot_copier: Callable[[str, Path], None] | None = None,
        log_collector: Callable[[int], object] | None = None,
    ):
        """
        Configure the recorder.

        Parameters
        ----------
        prometheus_url : str
            Live Prometheus base URL.
        prometheus_container : Container
            Docker container running Prometheus, for copying the snapshot.
        db_path : Path
            Agent SQLite database on the host.
        sandbox_log_dir : Path
            Host directory of sandbox logs.
        recordings_dir : Path
            Root of recordings.
        log_services_list : list[str]
            Allowlisted services whose logs are kept.
        log_lookback_minutes : int
            Minutes of logs kept before the fault started.
        snapshot_copier : Callable[[str, Path], None] | None
            Copies a snapshot by name into a directory; the Docker container copy when None.
        log_collector : Callable[[int], object] | None
            Called with the number of minutes to cover before logs are read from
            `sandbox_log_dir`, to fill it from a source that has no log files, such as the
            Kubernetes API.
        """
        self.snapshot_copier = snapshot_copier
        self.log_collector = log_collector
        self.prometheus_url = prometheus_url
        self.prometheus_container = prometheus_container
        self.db_path = db_path
        self.sandbox_log_dir = sandbox_log_dir
        self.recordings_dir = recordings_dir
        self.log_services_list = log_services_list
        self.log_lookback = timedelta(minutes=log_lookback_minutes)

    def record(
        self,
        entry: FaultManifestEntry,
        agent_incident_ids: list[str],
        window_start: datetime,
        window_end: datetime,
        live_timing: dict | None = None,
    ) -> Path:
        """
        Record one closed incident.

        Parameters
        ----------
        entry : FaultManifestEntry
            Ground truth, with `ended_at` set.
        agent_incident_ids : list[str]
            Agent incidents opened during the window.
        window_start : datetime
            Fault start (aware).
        window_end : datetime
            Time the incident closed (aware).
        live_timing : dict | None
            Live latencies measured by the harness.

        Returns
        -------
        recording_dir : Path
            The written directory.
        """
        recording_dir = self.recordings_dir / entry.incident_id
        if recording_dir.exists():
            shutil.rmtree(recording_dir)
        recording_dir.mkdir(parents=True)

        snapshot_name = take_snapshot(self.prometheus_url)
        if self.snapshot_copier is not None:
            self.snapshot_copier(snapshot_name, recording_dir / "tsdb")
        else:
            copy_snapshot_from_container(
                self.prometheus_container, snapshot_name, recording_dir / "tsdb"
            )

        webhooks_list = list_webhooks(
            window_start.isoformat(), window_end.isoformat(), db_path=self.db_path
        )
        (recording_dir / "webhooks.jsonl").write_text(
            "".join(json.dumps(row, default=str) + "\n" for row in webhooks_list)
        )

        if self.log_collector is not None:
            covered = window_end - (window_start - self.log_lookback)
            self.log_collector(math.ceil(covered.total_seconds() / 60) + 1)
        line_counts = copy_log_window(
            self.sandbox_log_dir,
            recording_dir / "logs",
            self.log_services_list,
            window_start - self.log_lookback,
            window_end,
        )

        incidents_list = [
            incident
            for incident_id in agent_incident_ids
            if (incident := get_incident(incident_id, db_path=self.db_path)) is not None
        ]
        (recording_dir / "agent_incidents.json").write_text(
            json.dumps(incidents_list, indent=2, default=str)
        )
        (recording_dir / "manifest.json").write_text(entry.model_dump_json(indent=2))

        build_response = httpx.get(f"{self.prometheus_url}/api/v1/status/buildinfo", timeout=10)
        meta_dict = {
            "format_version": RECORDING_FORMAT_VERSION,
            "incident_id": entry.incident_id,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "snapshot_name": snapshot_name,
            "prometheus_build": build_response.json().get("data", {}),
            "agent_incident_ids": agent_incident_ids,
            "eval_ts": [
                (incident.get("state_json") or {}).get("eval_ts") for incident in incidents_list
            ],
            "log_line_counts": line_counts,
            "webhook_count": len(webhooks_list),
            "live_timing": live_timing or {},
        }
        (recording_dir / "meta.json").write_text(json.dumps(meta_dict, indent=2))
        logger.info("recorded incident", extra={"incident_id": entry.incident_id})
        return recording_dir
