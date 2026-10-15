"""Traffic generator: open-loop Poisson arrivals at a configurable rate with a
configurable shift of the request feature distribution, both read from Redis."""

import asyncio
import random
import time

import httpx
import redis.asyncio as redis_async
from prometheus_client import Counter, Gauge, start_http_server

from sandbox.common.env import env_float, env_int, env_str
from sandbox.common.jsonlog import ServiceLogger
from sandbox.common.keys import (
    ENTITY_COUNT,
    REQUEST_FEATURES_LIST,
    TRAFFIC_RATE_MULTIPLIER_KEY,
    TRAFFIC_SHIFT_SIGMA_KEY,
)

# ============= Configuration =============

SERVICE = "traffic-gen"
METRICS_PORT = 9105
CONTROL_POLL_SECONDS = 2.0
SUMMARY_INTERVAL_SECONDS = 10.0
MAX_IN_FLIGHT = 400

SENT_TOTAL = Counter("sandbox_traffic_requests_total", "Requests sent", ["service", "outcome"])
TARGET_RATE = Gauge("sandbox_traffic_target_rps", "Target request rate", ["service"])
SHIFT_SIGMA = Gauge("sandbox_traffic_shift_sigma", "Feature distribution shift", ["service"])


class Controls:
    """Rate multiplier and distribution shift, refreshed from Redis."""

    def __init__(self):
        self.rate_multiplier = 1.0
        self.shift_sigma = 0.0


async def poll_controls(client, controls: Controls, logger: ServiceLogger) -> None:
    """Refresh controls from Redis, keeping the last values when Redis is unreachable."""
    while True:
        try:
            rate_raw, shift_raw = await client.mget(
                TRAFFIC_RATE_MULTIPLIER_KEY, TRAFFIC_SHIFT_SIGMA_KEY
            )
            new_rate = float(rate_raw) if rate_raw else 1.0
            new_shift = float(shift_raw) if shift_raw else 0.0
            if (new_rate, new_shift) != (controls.rate_multiplier, controls.shift_sigma):
                logger.info(
                    "traffic controls changed", rate_multiplier=new_rate, shift_sigma=new_shift
                )
            controls.rate_multiplier, controls.shift_sigma = new_rate, new_shift
        except (redis_async.RedisError, OSError, ValueError):
            pass
        await asyncio.sleep(CONTROL_POLL_SECONDS)


def request_body(shift_sigma: float, rng: random.Random) -> dict:
    """One-line helper drawing a request with features from N(shift, 1)."""
    return {
        "entity_id": rng.randrange(ENTITY_COUNT),
        "features": [rng.gauss(shift_sigma, 1.0) for _ in REQUEST_FEATURES_LIST],
    }


async def send_one(http_client: httpx.AsyncClient, url: str, body: dict, stats_dict: dict) -> None:
    """Send one request and count its outcome."""
    started = time.monotonic()
    try:
        response = await http_client.post(url, json=body)
        outcome = "ok" if response.status_code == 200 else f"http_{response.status_code}"
    except httpx.TimeoutException:
        outcome = "timeout"
    except httpx.HTTPError:
        outcome = "connection_error"
    SENT_TOTAL.labels(SERVICE, outcome).inc()
    stats_dict[outcome] = stats_dict.get(outcome, 0) + 1
    stats_dict["latency_sum"] = stats_dict.get("latency_sum", 0.0) + time.monotonic() - started


async def run() -> None:
    """Generate traffic forever."""
    logger = ServiceLogger(SERVICE)
    base_rate = env_float("BASE_RATE_RPS", 10.0, 0.1, 500.0)
    url = env_str("TARGET_URL", "http://model-server:8080/predict")
    timeout_seconds = env_float("REQUEST_TIMEOUT_SECONDS", 15.0, 0.5, 120.0)
    rng = random.Random(env_int("TRAFFIC_SEED", 5, 0, 2**31))
    client = redis_async.from_url(env_str("REDIS_URL", "redis://redis:6379/0"), socket_timeout=2)
    controls = Controls()
    start_http_server(METRICS_PORT)
    asyncio.create_task(poll_controls(client, controls, logger))
    logger.info("traffic generator started", base_rate_rps=base_rate, target=url)

    in_flight: set[asyncio.Task] = set()
    stats_dict: dict = {}
    summary_started = time.monotonic()
    limits = httpx.Limits(max_connections=MAX_IN_FLIGHT, max_keepalive_connections=20)
    async with httpx.AsyncClient(timeout=timeout_seconds, limits=limits) as http_client:
        while True:
            rate = base_rate * controls.rate_multiplier
            TARGET_RATE.labels(SERVICE).set(rate)
            SHIFT_SIGMA.labels(SERVICE).set(controls.shift_sigma)
            await asyncio.sleep(rng.expovariate(rate))
            if len(in_flight) >= MAX_IN_FLIGHT:
                SENT_TOTAL.labels(SERVICE, "dropped").inc()
                continue
            task = asyncio.create_task(
                send_one(http_client, url, request_body(controls.shift_sigma, rng), stats_dict)
            )
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)

            if time.monotonic() - summary_started >= SUMMARY_INTERVAL_SECONDS:
                completed = sum(v for k, v in stats_dict.items() if k != "latency_sum")
                logger.info(
                    "traffic summary",
                    target_rps=round(rate, 2),
                    in_flight=len(in_flight),
                    outcomes={k: v for k, v in stats_dict.items() if k != "latency_sum"},
                    mean_latency_seconds=round(stats_dict.get("latency_sum", 0.0) / completed, 3)
                    if completed
                    else None,
                )
                stats_dict = {}
                summary_started = time.monotonic()


if __name__ == "__main__":
    asyncio.run(run())
