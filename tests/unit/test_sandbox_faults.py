"""Tests for retraining validation, the fault injector logic with a fake backend, and the
recorder and replay helpers."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from incidentpilot.eval.manifest import read_manifest
from incidentpilot.replay.backend import load_recording, replay_tool_context
from incidentpilot.replay.recorder import copy_log_window
from sandbox.common.keys import (
    DRIFT_PAUSED_KEY,
    RETRAIN_PAUSED_KEY,
    TRAFFIC_RATE_MULTIPLIER_KEY,
)
from sandbox.fault_injector.faults import FaultInjector, invalid_batch_content, noise_log_lines
from sandbox.retrain_job.training import fit_logistic, generate_batch, write_batch
from sandbox.retrain_job.validation import validate_batch

pytestmark = pytest.mark.unit


# ============= Retraining =============


def test_generated_batch_validates_and_trains(tmp_path):
    """A generated batch passes validation and the fit beats a constant predictor."""
    path = tmp_path / "batch_0000.jsonl"
    write_batch(path, generate_batch(1000, seed=3))

    report, rows_list = validate_batch(path)
    _, _, log_loss = fit_logistic(rows_list)

    assert report.valid and len(rows_list) == 1000
    assert log_loss < 0.69


@pytest.mark.parametrize("fraction", [0.2, 1.0])
def test_invalid_batch_fails_validation(tmp_path, fraction):
    """The F4 batch is always rejected, with violations counted per rule."""
    path = tmp_path / "batch_inj.jsonl"
    path.write_text(invalid_batch_content(fraction, seed=4))

    report, _ = validate_batch(path)

    assert not report.valid
    assert sum(report.violation_counts.values()) >= 0.1 * report.rows
    assert report.examples_list


def test_noise_lines_are_valid_sandbox_log_lines():
    lines = noise_log_lines("traffic-gen", 3, seed=1)

    assert len(lines) == 3
    assert all(json.loads(line)["level"] == "WARNING" for line in lines)


# ============= Injector =============


class FakeBackend:
    """Records every backend call."""

    def __init__(self):
        self.calls_list: list[tuple] = []
        self.has_batches = False

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls_list.append((name, *args))
            if name == "write_training_batch":
                self.has_batches = True
            if name == "remove_injected_batches":
                had_batches, self.has_batches = self.has_batches, False
                return had_batches
            return None

        return record


def planned(fault_id: str, params: dict, distractor=None) -> dict:
    return {
        "incident_id": f"compose-dev-{fault_id}-00",
        "fault_id": fault_id,
        "split": "dev",
        "seed": 7,
        "params": params,
        "distractor": distractor,
    }


@pytest.mark.parametrize(
    ("fault_id", "params", "expected_call"),
    [
        ("F1", {"latency_ms": 500}, ("add_latency_toxic", 500)),
        ("F2", {"corruption": "nan_weights"}, ("load_corrupted_model", "nan_weights")),
        ("F3", {"stop_signal": "SIGKILL"}, ("stop_service", "feature-worker", "SIGKILL")),
        ("F5", {"rate_multiplier": 5.0}, ("set_key", TRAFFIC_RATE_MULTIPLIER_KEY, "5.0")),
        ("F7", {"stop_signal": "SIGTERM"}, ("stop_service", "redis", "SIGTERM")),
        ("F8", {"leak_mb_per_second": 4.0}, ("enable_leak", 4.0)),
    ],
)
def test_each_fault_maps_to_its_backend_operation(tmp_path, fault_id, params, expected_call):
    backend = FakeBackend()
    injector = FaultInjector(backend, tmp_path / "faults.jsonl", "compose")

    injector.inject(planned(fault_id, params))

    assert expected_call in backend.calls_list


def test_inject_writes_ground_truth_and_clear_closes_it(tmp_path):
    """The manifest carries expected values; clearing appends `ended_at` and restarts the
    retrain job when an invalid batch was written."""
    backend = FakeBackend()
    manifest_path = tmp_path / "faults.jsonl"
    injector = FaultInjector(backend, manifest_path, "compose")

    injector.inject(planned("F4", {"invalid_fraction": 0.5}))
    injector.clear_all()
    entry = read_manifest(manifest_path)[0]

    assert entry.expected_action.action == "pause_retraining"
    assert entry.ended_at is not None and entry.started_at is not None
    assert ("delete_key", RETRAIN_PAUSED_KEY) in backend.calls_list
    assert ("restart_service", "retrain-job") in backend.calls_list


def test_clear_restarts_redis_before_touching_keys(tmp_path):
    """Keys live in Redis, so Redis must be running before they are deleted."""
    backend = FakeBackend()
    FaultInjector(backend, tmp_path / "faults.jsonl", "compose").clear_all()
    names_list = [call[0] for call in backend.calls_list]

    assert names_list.index("ensure_running") < names_list.index("delete_key")


def test_low_severity_distractor_pauses_drift_monitor(tmp_path):
    backend = FakeBackend()
    injector = FaultInjector(backend, tmp_path / "faults.jsonl", "compose")

    entry = injector.inject(
        planned(
            "F3",
            {"stop_signal": "SIGTERM"},
            {"kind": "low_severity_alert", "params": {}, "expected_alert": "DriftMonitorStale"},
        )
    )

    assert ("set_key", DRIFT_PAUSED_KEY, "1") in backend.calls_list
    assert entry.distractor.expected_alert == "DriftMonitorStale"


# ============= Recorder and replay =============


def test_copy_log_window_keeps_only_the_window(tmp_path):
    source_dir, destination_dir = tmp_path / "live", tmp_path / "rec"
    source_dir.mkdir()
    start = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    lines = [
        json.dumps({"ts": (start + timedelta(minutes=offset)).isoformat(), "event": str(offset)})
        for offset in (-5, 1, 2, 30)
    ]
    (source_dir / "model-server.jsonl").write_text("\n".join([*lines, "junk"]) + "\n")

    counts = copy_log_window(
        source_dir, destination_dir, ["model-server", "redis"], start, start + timedelta(minutes=5)
    )

    assert counts == {"model-server": 2, "redis": 0}


def write_recording(path, eval_ts: str) -> None:
    from incidentpilot.eval.manifest import FaultManifestEntry, expected_fields_for_fault

    (path / "logs").mkdir(parents=True)
    entry = FaultManifestEntry(
        incident_id="compose-dev-F3-00",
        fault_id="F3",
        backend="compose",
        split="dev",
        seed=1,
        **expected_fields_for_fault("F3"),
    )
    (path / "manifest.json").write_text(entry.model_dump_json())
    (path / "meta.json").write_text(json.dumps({"eval_ts": [eval_ts]}))
    (path / "webhooks.jsonl").write_text(json.dumps({"received_at": eval_ts, "payload": {}}) + "\n")


def test_load_recording_and_replay_context(tmp_path):
    """Replay pins the clock, runs dry, and captures Slack output."""
    eval_ts = "2026-10-01T12:00:00+00:00"
    write_recording(tmp_path, eval_ts)

    recording = load_recording(tmp_path)
    context = replay_tool_context(recording, "http://127.0.0.1:1", recording.eval_ts(0))
    context.slack_sink({"text": "hello"})

    assert recording.entry.fault_id == "F3"
    assert context.now() == datetime.fromisoformat(eval_ts)
    assert context.o_dry_run is True
    assert context.sent_messages_list == [{"text": "hello"}]
    assert recording.eval_ts(5) is None
