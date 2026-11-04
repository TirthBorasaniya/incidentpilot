"""Tests for recording an incident from a Kubernetes sandbox: snapshot copy through pod exec,
safe archive extraction, and the pluggable snapshot copier and log collector."""

import base64
import io
import json
import tarfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from incidentpilot.common.audit import init_db
from incidentpilot.eval.manifest import FaultManifestEntry, expected_fields_for_fault
from incidentpilot.replay import recorder as recorder_module
from incidentpilot.replay.recorder import (
    IncidentRecorder,
    copy_snapshot_from_container,
    copy_snapshot_from_pod,
    extract_snapshot_archive,
)

pytestmark = pytest.mark.unit


def snapshot_tar(extra_members: list[tarfile.TarInfo] | None = None) -> bytes:
    """A tar archive shaped like a Prometheus snapshot directory."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content in [
            ("snap-1/01BLOCK/meta.json", b'{"ulid": "01BLOCK"}'),
            ("snap-1/01BLOCK/index", b"index-bytes"),
        ]:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        for member in extra_members or []:
            archive.addfile(member, io.BytesIO(b"x" * member.size))
    return buffer.getvalue()


class FakeStream:
    """Mimics the streamed exec response: stdout arrives in chunks until the stream closes."""

    def __init__(self, text: str, chunk_size: int = 100):
        self.chunks_list = [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]
        self.closed = False

    def is_open(self):
        return bool(self.chunks_list)

    def update(self, timeout):
        pass

    def peek_stdout(self):
        return bool(self.chunks_list)

    def read_stdout(self):
        return self.chunks_list.pop(0)

    def close(self):
        self.closed = True


def test_archive_extraction_drops_the_top_directory_and_unsafe_members(tmp_path):
    """Only regular members under the snapshot directory are written, never links or `..`."""
    symlink = tarfile.TarInfo("snap-1/escape")
    symlink.type = tarfile.SYMTYPE
    symlink.linkname = "/etc/passwd"
    traversal = tarfile.TarInfo("snap-1/../outside.txt")
    traversal.size = 1

    extract_snapshot_archive(snapshot_tar([symlink, traversal]), tmp_path / "tsdb")

    written = sorted(
        path.relative_to(tmp_path / "tsdb").as_posix()
        for path in (tmp_path / "tsdb").rglob("*")
        if path.is_file()
    )
    assert written == ["01BLOCK/index", "01BLOCK/meta.json"]
    assert not (tmp_path / "outside.txt").exists()


def test_pod_copy_transfers_the_archive_base64_encoded_then_removes_it(tmp_path):
    """The binary archive crosses the text exec stream as base64, and the pod copy is deleted."""
    commands_list: list[list[str]] = []
    streams_list: list[FakeStream] = []

    def exec_fn(function, pod, namespace, **kwargs):
        commands_list.append(kwargs["command"])
        assert (pod, namespace, kwargs["container"]) == (
            "prometheus-kps-prometheus-0",
            "monitoring",
            "prometheus",
        )
        assert kwargs["_preload_content"] is False
        text = (
            base64.b64encode(snapshot_tar()).decode() if "tar cf" in kwargs["command"][-1] else ""
        )
        streams_list.append(FakeStream(text))
        return streams_list[-1]

    api = SimpleNamespace(connect_get_namespaced_pod_exec=object())
    copy_snapshot_from_pod(
        api,
        "monitoring",
        "prometheus-kps-prometheus-0",
        "prometheus",
        "snap-1",
        tmp_path / "tsdb",
        exec_fn,
    )

    assert (tmp_path / "tsdb" / "01BLOCK" / "meta.json").read_text() == '{"ulid": "01BLOCK"}'
    assert commands_list[0][:2] == ["/bin/sh", "-c"] and "tar cf -" in commands_list[0][2]
    assert "snap-1" in commands_list[0][2] and commands_list[0][2].endswith("| base64")
    assert commands_list[1][2] == "rm -rf /prometheus/snapshots/snap-1"
    assert all(stream.closed for stream in streams_list)


def test_container_copy_still_works_through_the_shared_extraction(tmp_path):
    """The Compose path is unchanged apart from sharing the extraction."""
    removed_list: list[list[str]] = []
    container = SimpleNamespace(
        get_archive=lambda path: (iter([snapshot_tar()]), {}),
        exec_run=lambda command: removed_list.append(command),
    )

    copy_snapshot_from_container(container, "snap-1", tmp_path / "tsdb")

    assert (tmp_path / "tsdb" / "01BLOCK" / "index").read_bytes() == b"index-bytes"
    assert removed_list == [["rm", "-rf", "/prometheus/snapshots/snap-1"]]


def test_recording_uses_the_injected_copier_and_collects_logs_first(tmp_path, monkeypatch):
    """A Kubernetes recording copies the snapshot with the pod copier and fills the log
    directory from the API before the window is cut."""
    db_path = tmp_path / "agent.db"
    init_db(db_path)
    log_dir = tmp_path / "pod-logs"
    window_start = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    window_end = window_start + timedelta(minutes=6)
    in_window = json.dumps(
        {"ts": (window_start + timedelta(minutes=1)).isoformat(), "event": "oom"}
    )
    calls_list: list[tuple] = []

    def copier(snapshot_name, destination):
        calls_list.append(("copy", snapshot_name))
        destination.mkdir(parents=True)
        (destination / "block").write_text("data")

    def collector(minutes):
        calls_list.append(("collect", minutes))
        log_dir.mkdir(exist_ok=True)
        (log_dir / "model-server.jsonl").write_text(in_window + "\n")

    monkeypatch.setattr(recorder_module, "take_snapshot", lambda url: "snap-9")
    monkeypatch.setattr(
        recorder_module.httpx,
        "get",
        lambda url, timeout: SimpleNamespace(json=lambda: {"data": {}}),
    )
    entry = FaultManifestEntry(
        incident_id="kubernetes-heldout-F10-00",
        fault_id="F10",
        backend="kubernetes",
        split="heldout",
        seed=1,
        **expected_fields_for_fault("F10"),
    )
    recorder = IncidentRecorder(
        "http://prometheus.test",
        None,
        db_path,
        log_dir,
        tmp_path / "recordings",
        ["model-server"],
        30,
        snapshot_copier=copier,
        log_collector=collector,
    )

    directory = recorder.record(entry, [], window_start, window_end)

    assert [call[0] for call in calls_list] == ["copy", "collect"]
    assert calls_list[0] == ("copy", "snap-9")
    assert calls_list[1][1] >= 36  # the 30 minute lookback plus the six minute incident
    assert (directory / "tsdb" / "block").read_text() == "data"
    assert (directory / "logs" / "model-server.jsonl").read_text().strip() == in_window
    assert json.loads((directory / "meta.json").read_text())["log_line_counts"] == {
        "model-server": 1
    }
