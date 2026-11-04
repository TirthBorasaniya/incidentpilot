"""Tests for the retrain job's one-shot mode used by the Kubernetes CronJob."""

import json

import pytest

from sandbox.common.jsonlog import ServiceLogger
from sandbox.model_server.registry import ModelRegistry
from sandbox.retrain_job.job import RUN_COUNTS_FILE, SERVICE, run_once_and_push
from sandbox.retrain_job.training import generate_batch, write_batch

pytestmark = pytest.mark.unit


class Pusher:
    """Captures what would be pushed: the gateway, the job name and the sample values."""

    def __init__(self):
        self.pushes_list: list[dict] = []

    def __call__(self, gateway, job, registry, timeout):
        def value(name, **labels):
            return registry.get_sample_value(name, {"service": SERVICE, **labels})

        self.pushes_list.append(
            {
                "gateway": gateway,
                "job": job,
                "succeeded": value("sandbox_retrain_runs_total", status="succeeded"),
                "failed": value("sandbox_retrain_runs_total", status="failed"),
                "last_success": value("sandbox_retrain_last_run_success"),
                "last_ts": value("sandbox_retrain_last_run_timestamp_seconds"),
                "paused": value("sandbox_retrain_paused"),
            }
        )


@pytest.fixture
def parts(tmp_path):
    training_dir = tmp_path / "training"
    training_dir.mkdir()
    registry = ModelRegistry(str(tmp_path / "models"))
    logger = ServiceLogger(SERVICE, log_dir=str(tmp_path / "logs"), o_stdout=False)
    return training_dir, registry, logger


def test_a_successful_run_registers_a_model_and_pushes_success(parts):
    """The first pod seeds a valid batch, registers a version and pushes the gauges."""
    training_dir, registry, logger = parts
    pusher = Pusher()

    assert run_once_and_push(training_dir, registry, logger, "pushgateway.test:9091", pusher)

    [push] = pusher.pushes_list
    assert push["gateway"] == "pushgateway.test:9091" and push["job"] == SERVICE
    assert push["succeeded"] == 1.0 and push["failed"] == 0.0
    assert push["last_success"] == 1.0 and push["last_ts"] > 0
    assert len(registry.state()["versions"]) == 1


def test_a_failing_batch_pushes_failure_and_registers_nothing(parts):
    """An invalid batch fails validation; the pushed gauge is 0 and no version is added."""
    training_dir, registry, logger = parts
    write_batch(training_dir / "batch_inj_bad.jsonl", [{"invalid": True}] * 50)
    pusher = Pusher()

    assert not run_once_and_push(training_dir, registry, logger, "g:9091", pusher)

    [push] = pusher.pushes_list
    assert push["failed"] == 1.0 and push["last_success"] == 0.0
    assert registry.state()["versions"] == {}


def test_the_run_counter_continues_across_pods(parts):
    """Each one-shot pod restores the totals from the volume, so the counter never resets."""
    training_dir, registry, logger = parts
    pusher = Pusher()
    write_batch(training_dir / "batch_0001.jsonl", generate_batch(300, seed=1))

    run_once_and_push(training_dir, registry, logger, "g:9091", pusher)
    run_once_and_push(training_dir, registry, logger, "g:9091", pusher)
    write_batch(training_dir / "batch_inj_bad.jsonl", [{"invalid": True}] * 50)
    run_once_and_push(training_dir, registry, logger, "g:9091", pusher)

    assert [(p["succeeded"], p["failed"]) for p in pusher.pushes_list] == [
        (1.0, 0.0),
        (2.0, 0.0),
        (2.0, 1.0),
    ]
    assert json.loads((training_dir / RUN_COUNTS_FILE).read_text()) == {"succeeded": 2, "failed": 1}


def test_the_pause_gauge_is_not_pushed(parts):
    """A suspended CronJob cannot push, so the paused state comes from the CronJob itself."""
    training_dir, registry, logger = parts
    pusher = Pusher()

    run_once_and_push(training_dir, registry, logger, "g:9091", pusher)

    assert pusher.pushes_list[0]["paused"] is None


def test_a_corrupt_counts_file_restarts_the_totals(parts):
    """An unreadable state file is treated as empty rather than failing the run."""
    training_dir, registry, logger = parts
    (training_dir / RUN_COUNTS_FILE).write_text("not json")
    pusher = Pusher()

    run_once_and_push(training_dir, registry, logger, "g:9091", pusher)

    assert pusher.pushes_list[0]["succeeded"] == 1.0


def test_the_counts_file_is_not_mistaken_for_a_batch(parts):
    """The run counts live beside the batches but are never read as training data."""
    training_dir, registry, logger = parts
    run_once_and_push(training_dir, registry, logger, "g:9091", Pusher())

    batch_names = sorted(path.name for path in training_dir.glob("batch_*.jsonl"))
    assert batch_names == ["batch_0000.jsonl"]
