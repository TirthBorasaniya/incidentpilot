"""Incident recorder: when a live incident closes, saves a Prometheus TSDB snapshot, the
raw webhook payloads with arrival times, the allowlisted service logs for the incident
window, the agent's incident records with their model calls, and the fault manifest entry under
recordings/{incident_id}/. `meta.json` is written last, so a recording without it is incomplete."""

import io
import json
import logging
import shutil
import subprocess
import tarfile
from datetime import datetime, timedelta
from pathlib import Path

import httpx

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


def docker_output(*arguments: str) -> bytes:
    """One-line helper running the `docker` command, which finds Docker wherever it listens."""
    return subprocess.run(
        ["docker", *arguments], capture_output=True, check=True, timeout=SNAPSHOT_TIMEOUT_SECONDS
    ).stdout


def copy_snapshot_from_container(container: str, snapshot_name: str, destination: Path) -> None:
    """
    Copy a snapshot directory out of the Prometheus container, then delete it there.

    Parameters
    ----------
    container : str
        Name of the live Prometheus container.
    snapshot_name : str
        Snapshot directory name.
    destination : Path
        Local directory that receives the TSDB blocks.
    """
    source_path = f"/prometheus/snapshots/{snapshot_name}"
    extract_snapshot_archive(docker_output("cp", f"{container}:{source_path}", "-"), destination)
    docker_output("exec", container, "rm", "-rf", source_path)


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
        prometheus_container: str,
        api_url: str,
        admin_token: str,
        sandbox_log_dir: Path,
        recordings_dir: Path,
        log_services_list: list[str],
        log_lookback_minutes: int,
    ):
        """
        Configure the recorder.

        Parameters
        ----------
        prometheus_url : str
            Live Prometheus base URL.
        prometheus_container : str
            Name of the Docker container running Prometheus, for copying the snapshot.
        api_url : str
            Agent API, which returns what the agent stored.
        admin_token : str
            Token of its admin endpoints.
        sandbox_log_dir : Path
            Host directory of sandbox logs.
        recordings_dir : Path
            Root of recordings.
        log_services_list : list[str]
            Allowlisted services whose logs are kept.
        log_lookback_minutes : int
            Minutes of logs kept before the fault started.
        """
        self.prometheus_url = prometheus_url
        self.prometheus_container = prometheus_container
        self.api_url = api_url
        self.admin_token = admin_token
        self.sandbox_log_dir = sandbox_log_dir
        self.recordings_dir = recordings_dir
        self.log_services_list = log_services_list
        self.log_lookback = timedelta(minutes=log_lookback_minutes)

    def stored(self, window_start: datetime, window_end: datetime) -> dict:
        """One-line helper asking the agent for the incidents, model calls and webhooks of a time
        window."""
        response = httpx.get(
            f"{self.api_url}/admin/record",
            params={"start": window_start.isoformat(), "end": window_end.isoformat()},
            headers={"X-Admin-Token": self.admin_token},
            timeout=SNAPSHOT_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()

    def record(
        self,
        entry: FaultManifestEntry,
        agent_incident_ids: list[str],
        window_start: datetime,
        window_end: datetime,
        live_timing: dict | None = None,
        details: dict | None = None,
    ) -> Path:
        """
        Record one closed incident.

        Parameters
        ----------
        entry : FaultManifestEntry
            Ground truth, with `ended_at` set.
        agent_incident_ids : list[str]
            Agent incidents opened during the window, the one of the fault first.
        window_start : datetime
            Fault start (aware).
        window_end : datetime
            Time the incident closed (aware).
        live_timing : dict | None
            Live latencies measured by the harness.
        details : dict | None
            Further keys of `meta.json`, for example the commit and the model.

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
        copy_snapshot_from_container(
            self.prometheus_container, snapshot_name, recording_dir / "tsdb"
        )

        stored_dict = self.stored(window_start, window_end)
        webhooks_list = stored_dict["webhooks"]
        (recording_dir / "webhooks.jsonl").write_text(
            "".join(json.dumps(row, default=str) + "\n" for row in webhooks_list)
        )

        line_counts = copy_log_window(
            self.sandbox_log_dir,
            recording_dir / "logs",
            self.log_services_list,
            window_start - self.log_lookback,
            window_end,
        )

        incident_dict = {incident["id"]: incident for incident in stored_dict["incidents"]}
        incidents_list = [
            incident_dict[incident_id]
            for incident_id in agent_incident_ids
            if incident_id in incident_dict
        ]
        (recording_dir / "agent_incidents.json").write_text(json.dumps(incidents_list, indent=2))
        calls_dict = {
            incident_id: stored_dict["model_calls"].get(incident_id, [])
            for incident_id in agent_incident_ids
        }
        (recording_dir / "model_calls.json").write_text(json.dumps(calls_dict, indent=2))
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
            **(details or {}),
        }
        (recording_dir / "meta.json").write_text(json.dumps(meta_dict, indent=2))
        logger.info("recorded incident", extra={"incident_id": entry.incident_id})
        return recording_dir
