"""Feature worker: refreshes the stored features of every entity in Redis on a fixed
interval and records the refresh time."""

import math
import time

import redis
from prometheus_client import Counter, Gauge, start_http_server

from sandbox.common.env import ConfigValueError, env_int, env_str
from sandbox.common.jsonlog import ServiceLogger
from sandbox.common.keys import (
    ENTITY_COUNT,
    FEATURE_KEY_TEMPLATE,
    FEATURES_LAST_UPDATE_KEY,
    STORED_FEATURES_LIST,
)

# ============= Configuration =============

SERVICE = "feature-worker"
METRICS_PORT = 9102
MIN_REFRESH_SECONDS = 5
MAX_REFRESH_SECONDS = 3600

LAST_UPDATE = Gauge(
    "sandbox_feature_last_update_timestamp_seconds",
    "Time of the last successful feature refresh",
    ["service"],
)
REFRESH_TOTAL = Counter("sandbox_feature_refresh_total", "Refresh attempts", ["service", "status"])
REFRESH_DURATION = Gauge(
    "sandbox_feature_refresh_duration_seconds", "Duration of the last refresh", ["service"]
)


# ============= Features =============


def stored_feature_values(entity_id: int, epoch: int) -> dict[str, str]:
    """
    Deterministic stored features for an entity at a refresh epoch.

    Parameters
    ----------
    entity_id : int
        Entity id in [0, ENTITY_COUNT).
    epoch : int
        Refresh counter; values drift slowly with it, as aggregates do.

    Returns
    -------
    feature_dict : dict[str, str]
        Feature name to value, formatted for a Redis hash.
    """
    return {
        name: f"{math.sin(entity_id * (index + 1) * 0.37 + epoch * 0.01):.5f}"
        for index, name in enumerate(STORED_FEATURES_LIST)
    }


def refresh(client: redis.Redis, epoch: int) -> None:
    """Write every entity's features and the refresh timestamp in one pipeline."""
    pipeline = client.pipeline(transaction=False)
    for entity_id in range(ENTITY_COUNT):
        pipeline.hset(
            FEATURE_KEY_TEMPLATE.format(entity_id=entity_id),
            mapping=stored_feature_values(entity_id, epoch),
        )
    pipeline.set(FEATURES_LAST_UPDATE_KEY, f"{time.time():.3f}")
    pipeline.execute()


# ============= Main loop =============


def main() -> None:
    """Validate configuration, then refresh forever."""
    logger = ServiceLogger(SERVICE)
    try:
        refresh_seconds = env_int(
            "REFRESH_INTERVAL_SECONDS", 30, MIN_REFRESH_SECONDS, MAX_REFRESH_SECONDS
        )
    except ConfigValueError as error:
        logger.error("invalid configuration, exiting", detail=str(error))
        raise SystemExit(2) from error

    client = redis.Redis.from_url(env_str("REDIS_URL", "redis://redis:6379/0"), socket_timeout=5)
    start_http_server(METRICS_PORT)
    logger.info("feature worker started", refresh_interval_seconds=refresh_seconds)

    epoch = 0
    while True:
        started = time.monotonic()
        try:
            refresh(client, epoch)
        except (redis.RedisError, OSError) as error:
            REFRESH_TOTAL.labels(SERVICE, "error").inc()
            logger.error("feature refresh failed", detail=str(error))
        else:
            LAST_UPDATE.labels(SERVICE).set(time.time())
            REFRESH_TOTAL.labels(SERVICE, "ok").inc()
            REFRESH_DURATION.labels(SERVICE).set(time.monotonic() - started)
            logger.info("features refreshed", entities=ENTITY_COUNT, epoch=epoch)
            epoch += 1
        time.sleep(max(0.0, refresh_seconds - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
