"""Replay backend: serves a recorded TSDB snapshot from a throwaway Prometheus, in a container or as
a program of this machine, pins every query to the incident's original evaluation time, reads the
recorded log window, and runs remediation in dry-run mode."""

import json
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx

from incidentpilot.common.config import load_config
from incidentpilot.common.settings import REPO_ROOT, get_settings
from incidentpilot.eval.manifest import FaultManifestEntry
from incidentpilot.tools.context import DefenseConfig, ToolContext
from incidentpilot.tools.logs import FileLogReader

# ============= Constants =============

REPLAY_WORK_DIR = REPO_ROOT / ".tmp" / "replay"
EMPTY_PROMETHEUS_CONFIG = "global:\n  scrape_interval: 1h\n"
READY_POLL_SECONDS = 0.5
STOP_TIMEOUT_SECONDS = 5


# ============= Recordings =============


@dataclass
class Recording:
    """A recorded incident loaded from disk."""

    path: Path
    meta: dict
    entry: FaultManifestEntry
    webhooks_list: list[dict]
    agent_incidents_list: list[dict] = field(default_factory=list)

    @property
    def tsdb_dir(self) -> Path:
        """Snapshot directory."""
        return self.path / "tsdb"

    @property
    def logs_dir(self) -> Path:
        """Recorded log directory."""
        return self.path / "logs"

    def eval_ts(self, index: int = 0) -> datetime | None:
        """Evaluation timestamp the live agent pinned for its `index`-th incident."""
        values_list = self.meta.get("eval_ts") or []
        if index >= len(values_list) or values_list[index] is None:
            return None
        return datetime.fromisoformat(values_list[index])


def load_recording(path: Path) -> Recording:
    """
    Load a recording directory.

    Parameters
    ----------
    path : Path
        `recordings/{incident_id}`.

    Returns
    -------
    recording : Recording
        Parsed recording.
    """
    webhooks_path = path / "webhooks.jsonl"
    webhooks_list = [
        json.loads(line) for line in webhooks_path.read_text().splitlines() if line.strip()
    ]
    agent_path = path / "agent_incidents.json"
    return Recording(
        path=path,
        meta=json.loads((path / "meta.json").read_text()),
        entry=FaultManifestEntry.model_validate_json((path / "manifest.json").read_text()),
        webhooks_list=webhooks_list,
        agent_incidents_list=json.loads(agent_path.read_text()) if agent_path.exists() else [],
    )


def list_recordings(recordings_dir: Path, split: str | None = None, backend: str | None = None):
    """
    Load every recording, optionally filtered by split and backend.

    Parameters
    ----------
    recordings_dir : Path
        Root of recordings.
    split : str | None
        `dev` or `heldout`.
    backend : str | None
        `compose`.

    Returns
    -------
    recordings_list : list[Recording]
        Recordings sorted by incident id.
    """
    if not recordings_dir.exists():
        return []
    recordings_list = [
        load_recording(path)
        for path in sorted(recordings_dir.iterdir())
        if (path / "meta.json").exists()
    ]
    return [
        recording
        for recording in recordings_list
        if (split is None or recording.entry.split == split)
        and (backend is None or recording.entry.backend == backend)
    ]


# ============= Replay Prometheus =============


def free_port() -> int:
    """One-line helper returning an unused local TCP port."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def snapshot_flags(config_path: str, data_dir: str) -> list[str]:
    """One-line helper returning the Prometheus flags that serve a snapshot of any age."""
    return [
        f"--config.file={config_path}",
        f"--storage.tsdb.path={data_dir}",
        "--storage.tsdb.retention.time=100y",
    ]


def start_container(work_dir: Path, port: int, image: str, docker_client) -> Callable[[], None]:
    """One-line helper starting Prometheus in a container; returns the function that stops it."""
    import docker

    container = (docker_client or docker.from_env()).containers.run(
        image,
        command=snapshot_flags("/etc/prometheus/prometheus.yml", "/prometheus"),
        volumes={
            str(work_dir / "data"): {"bind": "/prometheus", "mode": "rw"},
            str(work_dir / "prometheus.yml"): {
                "bind": "/etc/prometheus/prometheus.yml",
                "mode": "ro",
            },
        },
        ports={"9090/tcp": ("127.0.0.1", port)},
        user="root",
        detach=True,
        remove=True,
    )
    return lambda: container.stop(timeout=STOP_TIMEOUT_SECONDS)


def start_program(work_dir: Path, port: int, binary: Path) -> Callable[[], None]:
    """One-line helper starting Prometheus as a program; returns the function that stops it."""
    process = subprocess.Popen(
        [
            str(binary),
            *snapshot_flags(str(work_dir / "prometheus.yml"), str(work_dir / "data")),
            f"--web.listen-address=127.0.0.1:{port}",
            "--log.level=warn",
        ]
    )

    def stop() -> None:
        process.terminate()
        try:
            process.wait(STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()

    return stop


@contextmanager
def replay_prometheus(recording: Recording, docker_client=None) -> Iterator[str]:
    """
    Run Prometheus on a copy of the recorded snapshot and yield its URL. The program named by
    `PROMETHEUS_BINARY` takes the place of a container where there is no Docker.

    Parameters
    ----------
    recording : Recording
        Recording to serve.
    docker_client : docker.DockerClient | None
        Docker client; created from the environment when None.

    Yields
    ------
    prometheus_url : str
        Base URL of the replay Prometheus.
    """
    replay_config = load_config("replay.yaml")
    binary = get_settings().prometheus_binary
    work_dir = REPLAY_WORK_DIR / recording.entry.incident_id
    if work_dir.exists():
        shutil.rmtree(work_dir)
    shutil.copytree(recording.tsdb_dir, work_dir / "data")
    (work_dir / "prometheus.yml").write_text(EMPTY_PROMETHEUS_CONFIG)
    port = free_port()

    stop = (
        start_program(work_dir, port, binary)
        if binary is not None
        else start_container(work_dir, port, replay_config["prometheus_image"], docker_client)
    )
    prometheus_url = f"http://127.0.0.1:{port}"
    try:
        wait_until_ready(prometheus_url, replay_config["replay_startup_timeout_seconds"])
        yield prometheus_url
    finally:
        stop()
        shutil.rmtree(work_dir, ignore_errors=True)


def wait_until_ready(prometheus_url: str, timeout_seconds: float) -> None:
    """Poll `/-/ready` until Prometheus has loaded its blocks."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{prometheus_url}/-/ready", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(READY_POLL_SECONDS)
    raise TimeoutError(f"replay Prometheus at {prometheus_url} not ready")


# ============= Tool context =============


def replay_tool_context(
    recording: Recording,
    prometheus_url: str,
    eval_ts: datetime,
    defenses: DefenseConfig | None = None,
    profile: str = "sandbox",
) -> ToolContext:
    """
    Build the tool context for a replayed run.

    Parameters
    ----------
    recording : Recording
        Recording being replayed.
    prometheus_url : str
        Replay Prometheus URL.
    eval_ts : datetime
        Pinned evaluation time.
    defenses : DefenseConfig | None
        Defense layers; all on when None.
    profile : str
        Deployment profile used for allowlists.

    Returns
    -------
    context : ToolContext
        Dry-run context pinned to the recording.
    """
    return ToolContext(
        prometheus_url=prometheus_url,
        log_reader=FileLogReader(recording.logs_dir),
        profile=profile,
        eval_ts=eval_ts,
        defenses=defenses or DefenseConfig(),
        o_dry_run=True,
    )
