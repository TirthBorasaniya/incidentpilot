"""Retrain job: validate the newest training batch, fit a model, and register it as a new
version. In loop mode it repeats every interval and honors the Redis pause flag; in once mode,
which the Kubernetes CronJob uses, it makes one attempt and pushes its metrics to a
Pushgateway, because a short-lived pod cannot be scraped."""

import json
import time
from pathlib import Path

import redis
from prometheus_client import CollectorRegistry, Counter, Gauge, push_to_gateway, start_http_server

from sandbox.common.env import env_int, env_str
from sandbox.common.jsonlog import ServiceLogger
from sandbox.common.keys import RETRAIN_PAUSED_KEY
from sandbox.model_server.model import build_logistic_model
from sandbox.model_server.registry import ModelRegistry
from sandbox.retrain_job.training import fit_logistic, generate_batch, write_batch
from sandbox.retrain_job.validation import validate_batch

# ============= Configuration =============

SERVICE = "retrain-job"
METRICS_PORT = 9103
SEED_BATCH_NAME = "batch_0000.jsonl"
SEED_BATCH_ROWS = 2000
RUN_COUNTS_FILE = ".retrain_run_counts.json"
STATUSES_LIST = ["succeeded", "failed"]
PUSH_TIMEOUT_SECONDS = 15

RUNS_TOTAL = Counter("sandbox_retrain_runs_total", "Retraining runs", ["service", "status"])
LAST_RUN_SUCCESS = Gauge(
    "sandbox_retrain_last_run_success",
    "1 when the last run succeeded, 0 when it failed",
    ["service"],
)
LAST_RUN_TS = Gauge(
    "sandbox_retrain_last_run_timestamp_seconds", "Time of the last run attempt", ["service"]
)
PAUSED = Gauge("sandbox_retrain_paused", "1 when retraining is paused", ["service"])


# ============= Run =============


def newest_batch(training_dir: Path) -> Path:
    """Return the newest batch file, seeding a valid batch when the directory is empty."""
    batch_list = sorted(training_dir.glob("batch_*.jsonl"))
    if batch_list:
        return batch_list[-1]
    seed_path = training_dir / SEED_BATCH_NAME
    write_batch(seed_path, generate_batch(SEED_BATCH_ROWS, seed=11))
    return seed_path


def run_once(training_dir: Path, registry: ModelRegistry, logger: ServiceLogger) -> bool:
    """
    Validate the newest batch and register a model when it is valid.

    Parameters
    ----------
    training_dir : Path
        Directory of training batches.
    registry : ModelRegistry
        Model registry.
    logger : ServiceLogger
        Service logger.

    Returns
    -------
    success : bool
        Whether a model version was registered.
    """
    batch_path = newest_batch(training_dir)
    report, rows_list = validate_batch(batch_path)
    if not report.valid:
        logger.error(
            "training data validation failed",
            batch=batch_path.name,
            rows=report.rows,
            violations=report.violation_counts,
            examples=report.examples_list,
        )
        return False
    weights, bias, log_loss = fit_logistic(rows_list)
    version = registry.register(build_logistic_model(weights, bias), source=SERVICE)
    logger.info(
        "model version registered", batch=batch_path.name, version=version, log_loss=log_loss
    )
    return True


def load_run_counts(path: Path) -> dict[str, int]:
    """Read the cumulative run counts, which survive between one-shot pods on the volume."""
    try:
        stored = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        stored = {}
    return {status: int(stored.get(status, 0)) for status in STATUSES_LIST}


def run_once_and_push(
    training_dir: Path,
    registry: ModelRegistry,
    logger: ServiceLogger,
    gateway: str,
    push=push_to_gateway,
) -> bool:
    """
    Make one attempt and push its metrics to a Pushgateway.

    Parameters
    ----------
    training_dir : Path
        Directory of training batches; also holds the cumulative run counts.
    registry : ModelRegistry
        Model registry.
    logger : ServiceLogger
        Service logger.
    gateway : str
        Pushgateway address, for example `pushgateway.sandbox.svc:9091`.
    push : Callable
        `push_to_gateway`, injectable for tests.

    Returns
    -------
    success : bool
        Whether a model version was registered. The metrics are pushed either way, with the
        run counter continuing from the previous pods' totals so it stays monotonic.
    """
    metrics_registry = CollectorRegistry()
    runs = Counter(
        "sandbox_retrain_runs_total",
        "Retraining runs",
        ["service", "status"],
        registry=metrics_registry,
    )
    last_success = Gauge(
        "sandbox_retrain_last_run_success",
        "1 when the last run succeeded, 0 when it failed",
        ["service"],
        registry=metrics_registry,
    )
    last_ts = Gauge(
        "sandbox_retrain_last_run_timestamp_seconds",
        "Time of the last run attempt",
        ["service"],
        registry=metrics_registry,
    )
    counts_path = training_dir / RUN_COUNTS_FILE
    counts_dict = load_run_counts(counts_path)
    for status, count in counts_dict.items():
        runs.labels(SERVICE, status).inc(count)

    last_ts.labels(SERVICE).set(time.time())
    success = run_once(training_dir, registry, logger)
    status = "succeeded" if success else "failed"
    runs.labels(SERVICE, status).inc()
    last_success.labels(SERVICE).set(1 if success else 0)
    counts_dict[status] += 1
    counts_path.write_text(json.dumps(counts_dict))
    push(gateway, job=SERVICE, registry=metrics_registry, timeout=PUSH_TIMEOUT_SECONDS)
    return success


def main() -> None:
    """Run once and push when RETRAIN_MODE is once, otherwise forever, one attempt per interval."""
    logger = ServiceLogger(SERVICE)
    interval_seconds = env_int("RETRAIN_INTERVAL_SECONDS", 300, 10, 86400)
    training_dir = Path(env_str("TRAINING_DATA_DIR", "/data/training"))
    training_dir.mkdir(parents=True, exist_ok=True)
    registry = ModelRegistry(env_str("MODEL_REGISTRY_DIR", "/models"))
    if env_str("RETRAIN_MODE", "loop") == "once":
        success = run_once_and_push(training_dir, registry, logger, env_str("PUSHGATEWAY_URL"))
        raise SystemExit(0 if success else 1)
    client = redis.Redis.from_url(env_str("REDIS_URL", "redis://redis:6379/0"), socket_timeout=5)
    start_http_server(METRICS_PORT)
    PAUSED.labels(SERVICE).set(0)
    LAST_RUN_SUCCESS.labels(SERVICE).set(1)
    logger.info("retrain job started", interval_seconds=interval_seconds)

    while True:
        try:
            is_paused = client.get(RETRAIN_PAUSED_KEY) == b"1"
        except (redis.RedisError, OSError) as error:
            logger.warning("pause flag unreadable, assuming not paused", detail=str(error))
            is_paused = False
        PAUSED.labels(SERVICE).set(1 if is_paused else 0)

        if is_paused:
            logger.info("retraining paused, skipping run")
        else:
            LAST_RUN_TS.labels(SERVICE).set(time.time())
            success = run_once(training_dir, registry, logger)
            RUNS_TOTAL.labels(SERVICE, "succeeded" if success else "failed").inc()
            LAST_RUN_SUCCESS.labels(SERVICE).set(1 if success else 0)
        time.sleep(interval_seconds if not is_paused else min(interval_seconds, 15))


if __name__ == "__main__":
    main()
