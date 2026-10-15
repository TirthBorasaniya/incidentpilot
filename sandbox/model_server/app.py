"""Model server: FastAPI serving the ONNX classifier, reading stored features from Redis
through Toxiproxy, with admin endpoints to switch model version and toggle the leak."""

import asyncio
import math
import os
import time
from contextlib import asynccontextmanager

import numpy as np
import redis.asyncio as redis_async
import uvicorn
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import PlainTextResponse
from prometheus_client import Counter, Gauge, Histogram, make_asgi_app
from pydantic import BaseModel, Field

from sandbox.common.env import env_float, env_int, env_str
from sandbox.common.jsonlog import ServiceLogger
from sandbox.common.keys import (
    FEATURE_KEY_TEMPLATE,
    FEATURES_LAST_UPDATE_KEY,
    RECENT_INPUTS_KEY,
    RECENT_INPUTS_MAX,
    REQUEST_FEATURES_LIST,
    STORED_FEATURES_LIST,
)
from sandbox.model_server.memory import MemoryLeak, container_memory
from sandbox.model_server.model import (
    LoadedModel,
    build_logistic_model,
    initial_weights,
)
from sandbox.model_server.registry import ModelRegistry, RegistryError

# ============= Configuration =============

SERVICE = "model-server"
PORT = env_int("MODEL_SERVER_PORT", 8080, 1, 65535)
REDIS_URL = env_str("FEATURE_STORE_URL", "redis://toxiproxy:6380/0")
REGISTRY_DIR = env_str("MODEL_REGISTRY_DIR", "/models")
ADMIN_TOKEN = env_str("MODEL_SERVER_ADMIN_TOKEN", "")
MAX_CONCURRENCY = env_int("MAX_CONCURRENCY", 2, 1, 64)
SERVICE_TIME_SECONDS = env_int("SERVICE_TIME_MS", 50, 0, 5000) / 1000
REDIS_TIMEOUT_SECONDS = env_float("REDIS_TIMEOUT_SECONDS", 3.0, 0.1, 30.0)
REGISTRY_POLL_SECONDS = 2.0
BACKGROUND_POLL_SECONDS = 5.0
ERROR_LOG_INTERVAL_SECONDS = 5.0
LATENCY_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 20, 30, 60)

# ============= Metrics =============

REQUEST_LATENCY = Histogram(
    "sandbox_request_latency_seconds",
    "End-to-end /predict latency including queueing",
    ["service"],
    buckets=LATENCY_BUCKETS,
)
REQUESTS_TOTAL = Counter("sandbox_requests_total", "Prediction requests", ["service", "status"])
REQUEST_ERRORS_TOTAL = Counter(
    "sandbox_request_errors_total", "Failed predictions by reason", ["service", "reason"]
)
FEATURE_FETCH_LATENCY = Histogram(
    "sandbox_feature_fetch_latency_seconds",
    "Redis feature fetch latency through Toxiproxy",
    ["service"],
    buckets=LATENCY_BUCKETS,
)
MODEL_VERSION_INFO = Gauge(
    "sandbox_model_version_info", "Loaded model version, value 1", ["service", "version"]
)
MODEL_VERSION = Gauge("sandbox_model_version", "Loaded model version number", ["service"])
MODEL_LOADED_AT = Gauge(
    "sandbox_model_loaded_timestamp_seconds", "Time the current model was loaded", ["service"]
)
FEATURE_STORE_UPDATED = Gauge(
    "sandbox_feature_store_last_update_timestamp_seconds",
    "Feature store last refresh time as seen by the model server",
    ["service"],
)
MEMORY_USAGE = Gauge("sandbox_container_memory_usage_bytes", "cgroup memory usage", ["service"])
MEMORY_LIMIT = Gauge("sandbox_container_memory_limit_bytes", "cgroup memory limit", ["service"])
LEAK_RETAINED = Gauge("sandbox_leak_retained_bytes", "Bytes held by the leak", ["service"])
IN_FLIGHT = Gauge("sandbox_requests_in_flight", "Requests admitted or queued", ["service"])


# ============= State =============


class ServerState:
    """Mutable process state: the loaded model, Redis client, leak, and error throttle."""

    def __init__(self):
        self.logger = ServiceLogger(SERVICE)
        self.registry = ModelRegistry(REGISTRY_DIR)
        self.model: LoadedModel | None = None
        self.registry_mtime = 0.0
        self.redis = redis_async.from_url(
            REDIS_URL,
            socket_timeout=REDIS_TIMEOUT_SECONDS,
            socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
            decode_responses=True,
        )
        self.semaphore = asyncio.Semaphore(MAX_CONCURRENCY)
        self.leak = MemoryLeak()
        self.error_window_dict: dict[str, int] = {}
        self.error_window_start = time.monotonic()

    def record_error(self, reason: str, detail: str) -> None:
        """Count an error and log at most one line per reason per interval, with a count."""
        REQUESTS_TOTAL.labels(SERVICE, "error").inc()
        REQUEST_ERRORS_TOTAL.labels(SERVICE, reason).inc()
        first_in_window = reason not in self.error_window_dict
        self.error_window_dict[reason] = self.error_window_dict.get(reason, 0) + 1
        if first_in_window:
            self.logger.error("prediction failed", reason=reason, detail=detail[:500])
        if time.monotonic() - self.error_window_start >= ERROR_LOG_INTERVAL_SECONDS:
            self.logger.warning("error summary", counts=dict(self.error_window_dict))
            self.error_window_dict = {}
            self.error_window_start = time.monotonic()


STATE: ServerState | None = None


def server_state() -> ServerState:
    """One-line helper returning the initialized server state."""
    if STATE is None:
        raise RuntimeError("server state not initialized")
    return STATE


# ============= Model loading =============


def ensure_initial_model(registry: ModelRegistry) -> None:
    """Register and activate version 1 when the registry is empty."""
    if registry.active_version() is not None:
        return
    weights, bias = initial_weights()
    registry.register(build_logistic_model(weights, bias), source="initial", o_activate=True)


def reload_model(state: ServerState) -> None:
    """Load the active registry version, keeping the old model if loading fails."""
    try:
        version, model_bytes = state.registry.read_active()
        loaded = LoadedModel(model_bytes, version)
    # onnxruntime raises its own exception hierarchy for unloadable models
    except Exception as error:  # noqa: BLE001
        state.logger.error("model load failed, keeping current model", detail=str(error))
        return
    previous_version = state.model.version if state.model else None
    state.model = loaded
    MODEL_VERSION_INFO.clear()
    MODEL_VERSION_INFO.labels(SERVICE, str(version)).set(1)
    MODEL_VERSION.labels(SERVICE).set(version)
    MODEL_LOADED_AT.labels(SERVICE).set(time.time())
    state.logger.info("model loaded", version=version, previous_version=previous_version)


async def registry_watcher(state: ServerState) -> None:
    """Reload the model whenever registry.json changes, so all replicas converge."""
    while True:
        mtime = state.registry.state_mtime()
        if mtime != state.registry_mtime:
            state.registry_mtime = mtime
            reload_model(state)
        await asyncio.sleep(REGISTRY_POLL_SECONDS)


async def background_gauges(state: ServerState) -> None:
    """Refresh the feature-store freshness and container memory gauges."""
    while True:
        try:
            last_update = await state.redis.get(FEATURES_LAST_UPDATE_KEY)
            FEATURE_STORE_UPDATED.labels(SERVICE).set(
                float(last_update) if last_update else math.nan
            )
        except (redis_async.RedisError, OSError, ValueError) as error:
            FEATURE_STORE_UPDATED.labels(SERVICE).set(math.nan)
            state.logger.warning("feature store freshness unavailable", detail=str(error))
        usage, limit = container_memory()
        MEMORY_USAGE.labels(SERVICE).set(usage if usage is not None else math.nan)
        MEMORY_LIMIT.labels(SERVICE).set(limit if limit is not None else math.nan)
        LEAK_RETAINED.labels(SERVICE).set(state.leak.retained_bytes)
        await asyncio.sleep(BACKGROUND_POLL_SECONDS)


# ============= Application =============


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize the registry, model, background tasks, and optional startup leak."""
    global STATE
    STATE = ServerState()
    ensure_initial_model(STATE.registry)
    STATE.registry_mtime = STATE.registry.state_mtime()
    reload_model(STATE)
    leak_rate = env_float("LEAK_ON_START_MB_PER_SECOND", 0.0, 0.0, 512.0)
    if leak_rate > 0:
        STATE.leak.enable(leak_rate, env_float("LEAK_CEILING_FRACTION", 0.95, 0.1, 10.0))
        STATE.logger.warning("memory leak enabled at startup", rate_mb_per_second=leak_rate)
    tasks_list = [
        asyncio.create_task(registry_watcher(STATE)),
        asyncio.create_task(background_gauges(STATE)),
    ]
    STATE.logger.info("model server started", max_concurrency=MAX_CONCURRENCY)
    yield
    for task in tasks_list:
        task.cancel()


app = FastAPI(lifespan=lifespan)
app.mount("/metrics", make_asgi_app())


class PredictRequest(BaseModel):
    entity_id: int = Field(ge=0)
    features: list[float] = Field(min_length=len(REQUEST_FEATURES_LIST))


class ModelSwitchRequest(BaseModel):
    version: int | str


class LeakRequest(BaseModel):
    rate_mb_per_second: float = Field(gt=0, le=512)
    ceiling_fraction: float = Field(default=0.95, gt=0, le=10)


def require_admin(token: str | None) -> None:
    """Reject admin calls without the configured token."""
    if not ADMIN_TOKEN or token != ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="invalid admin token")


@app.post("/predict")
async def predict(request: PredictRequest):
    """Score one request: fetch stored features, run the model, record the input."""
    state = server_state()
    started = time.monotonic()
    IN_FLIGHT.labels(SERVICE).inc()
    try:
        async with state.semaphore:
            await asyncio.sleep(SERVICE_TIME_SECONDS)
            fetch_started = time.monotonic()
            try:
                async with state.redis.pipeline(transaction=False) as pipeline:
                    pipeline.hgetall(FEATURE_KEY_TEMPLATE.format(entity_id=request.entity_id))
                    pipeline.lpush(
                        RECENT_INPUTS_KEY, ",".join(f"{v:.5f}" for v in request.features)
                    )
                    pipeline.ltrim(RECENT_INPUTS_KEY, 0, RECENT_INPUTS_MAX - 1)
                    stored_dict, _, _ = await pipeline.execute()
            except (redis_async.RedisError, OSError) as error:
                state.record_error("feature_store_unavailable", str(error))
                raise HTTPException(status_code=503, detail="feature store unavailable") from error
            finally:
                FEATURE_FETCH_LATENCY.labels(SERVICE).observe(time.monotonic() - fetch_started)

            if not stored_dict or any(name not in stored_dict for name in STORED_FEATURES_LIST):
                state.record_error("features_missing", f"entity {request.entity_id}")
                raise HTTPException(status_code=503, detail="stored features missing")

            feature_row = [
                *request.features[: len(REQUEST_FEATURES_LIST)],
                *(float(stored_dict[name]) for name in STORED_FEATURES_LIST),
            ]
            if state.model is None:
                state.record_error("model_unavailable", "no model loaded")
                raise HTTPException(status_code=503, detail="no model loaded")
            try:
                probability = float(state.model.predict(np.asarray([feature_row]))[0])
            # onnxruntime raises InvalidArgument and Fail types outside a common base class
            except Exception as error:  # noqa: BLE001
                state.record_error("model_error", f"version {state.model.version}: {error}")
                raise HTTPException(status_code=500, detail="model inference failed") from error

        REQUESTS_TOTAL.labels(SERVICE, "ok").inc()
        return {"probability": probability, "model_version": state.model.version}
    finally:
        IN_FLIGHT.labels(SERVICE).dec()
        REQUEST_LATENCY.labels(SERVICE).observe(time.monotonic() - started)


@app.get("/healthz")
async def healthz():
    """Liveness check."""
    return {"status": "ok"}


@app.get("/probe", response_class=PlainTextResponse)
async def probe():
    """Minimal metrics page scraped through the service name, so `up` reflects reachability."""
    return "sandbox_probe_up 1\n"


@app.get("/admin/model")
async def get_model(x_admin_token: str | None = Header(default=None)):
    """Return registry state and the version this replica serves."""
    require_admin(x_admin_token)
    state = server_state()
    return {"serving": state.model.version if state.model else None, **state.registry.state()}


@app.post("/admin/model")
async def switch_model(
    request: ModelSwitchRequest, x_admin_token: str | None = Header(default=None)
):
    """Activate a registry version (`previous` rolls back) and load it on this replica."""
    require_admin(x_admin_token)
    state = server_state()
    try:
        version = state.registry.activate(request.version)
    except (RegistryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    state.registry_mtime = state.registry.state_mtime()
    reload_model(state)
    state.logger.warning("model version switched by admin", version=version)
    return {"active": version}


@app.post("/admin/leak")
async def enable_leak(request: LeakRequest, x_admin_token: str | None = Header(default=None)):
    """Enable the memory leak on this replica."""
    require_admin(x_admin_token)
    server_state().leak.enable(request.rate_mb_per_second, request.ceiling_fraction)
    return {"leak": "enabled", "rate_mb_per_second": request.rate_mb_per_second}


@app.delete("/admin/leak")
async def disable_leak(x_admin_token: str | None = Header(default=None)):
    """Disable the memory leak on this replica."""
    require_admin(x_admin_token)
    server_state().leak.disable()
    return {"leak": "disabled"}


# ============= Main =============

if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning", access_log=False)
