"""Drift monitor: computes PSI of recent request features against the reference and
exports it per feature. Honors a Redis pause flag used by the distractor."""

import time

import numpy as np
import redis
from prometheus_client import Gauge, start_http_server

from sandbox.common.env import env_int, env_str
from sandbox.common.jsonlog import ServiceLogger
from sandbox.common.keys import DRIFT_PAUSED_KEY, RECENT_INPUTS_KEY, REQUEST_FEATURES_LIST
from sandbox.drift_monitor.psi import psi_against_standard_normal

# ============= Configuration =============

SERVICE = "drift-monitor"
METRICS_PORT = 9104
PSI_ALERT_THRESHOLD = 0.2

INPUT_PSI = Gauge("sandbox_input_psi", "PSI of a request feature", ["service", "feature"])
LAST_RUN_TS = Gauge(
    "sandbox_drift_last_run_timestamp_seconds", "Time of the last computation attempt", ["service"]
)
SAMPLE_SIZE = Gauge("sandbox_drift_sample_size", "Inputs used in the last computation", ["service"])


def parse_inputs(raw_list: list[bytes]) -> np.ndarray:
    """
    Parse comma-separated request feature rows, skipping malformed ones.

    Parameters
    ----------
    raw_list : list[bytes]
        Rows as stored by the model server.

    Returns
    -------
    matrix : np.ndarray
        Shape (n_rows, 4).
    """
    rows_list = []
    for raw in raw_list:
        try:
            values = [float(part) for part in raw.decode().split(",")]
        except (UnicodeDecodeError, ValueError):
            continue
        if len(values) >= len(REQUEST_FEATURES_LIST):
            rows_list.append(values[: len(REQUEST_FEATURES_LIST)])
    return np.asarray(rows_list).reshape(-1, len(REQUEST_FEATURES_LIST))


def main() -> None:
    """Compute PSI on an interval forever."""
    logger = ServiceLogger(SERVICE)
    interval_seconds = env_int("DRIFT_INTERVAL_SECONDS", 15, 5, 3600)
    window = env_int("DRIFT_WINDOW", 500, 50, 2000)
    client = redis.Redis.from_url(env_str("REDIS_URL", "redis://redis:6379/0"), socket_timeout=5)
    start_http_server(METRICS_PORT)
    logger.info("drift monitor started", interval_seconds=interval_seconds, window=window)

    while True:
        try:
            if client.get(DRIFT_PAUSED_KEY) == b"1":
                logger.info("drift computation paused")
                time.sleep(interval_seconds)
                continue
            LAST_RUN_TS.labels(SERVICE).set(time.time())
            matrix = parse_inputs(client.lrange(RECENT_INPUTS_KEY, 0, window - 1))
        except (redis.RedisError, OSError) as error:
            logger.error("recent inputs unavailable", detail=str(error))
            time.sleep(interval_seconds)
            continue

        SAMPLE_SIZE.labels(SERVICE).set(len(matrix))
        psi_dict = {
            name: psi_against_standard_normal(matrix[:, index])
            for index, name in enumerate(REQUEST_FEATURES_LIST)
        }
        for name, psi in psi_dict.items():
            INPUT_PSI.labels(SERVICE, name).set(psi)
        if max(psi_dict.values(), default=0.0) > PSI_ALERT_THRESHOLD:
            logger.warning(
                "input drift above threshold",
                psi={name: round(value, 4) for name, value in psi_dict.items()},
                sample_size=len(matrix),
            )
        time.sleep(interval_seconds)


if __name__ == "__main__":
    main()
