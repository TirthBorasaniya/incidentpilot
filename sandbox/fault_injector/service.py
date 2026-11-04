"""Fault injector HTTP service. It runs inside the sandbox network next to the services it
breaks; the evaluation harness drives it, and the agent has no route to it."""

import os
import threading
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from sandbox.common.env import env_int, env_str
from sandbox.common.jsonlog import ServiceLogger
from sandbox.fault_injector.faults import FaultBackend, FaultInjector

# ============= Configuration =============

SERVICE = "fault-injector"
TOKEN = env_str("INJECTOR_TOKEN", "")
PORT = env_int("INJECTOR_PORT", 8090, 1, 65535)


class InjectRequest(BaseModel):
    incident_id: str
    fault_id: str
    split: str
    seed: int
    params: dict = Field(default_factory=dict)
    distractor: dict | None = None


def build_injector() -> FaultInjector:
    """Construct the injector for the configured backend."""
    backend_name = env_str("INJECTOR_BACKEND", "compose")
    backend: FaultBackend
    manifest_path = Path(env_str("FAULT_MANIFEST_PATH", "/faults/faults.jsonl"))
    if backend_name == "kubernetes":
        from sandbox.fault_injector.k8s_backend import KubernetesFaultBackend

        backend = KubernetesFaultBackend.from_env()
    else:
        from sandbox.fault_injector.compose_backend import ComposeFaultBackend

        backend = ComposeFaultBackend(
            project=env_str("COMPOSE_PROJECT_NAME", "incidentpilot"),
            toxiproxy_url=env_str("TOXIPROXY_URL", "http://toxiproxy:8474"),
            redis_url=env_str("REDIS_URL", "redis://redis:6379/0"),
            registry_dir=env_str("MODEL_REGISTRY_DIR", "/models"),
            training_dir=env_str("TRAINING_DATA_DIR", "/data/training"),
            log_dir=env_str("SANDBOX_LOG_DIR", "/var/log/sandbox"),
            admin_token=env_str("MODEL_SERVER_ADMIN_TOKEN", ""),
        )
    return FaultInjector(backend, manifest_path, backend_name)


app = FastAPI()
LOGGER = ServiceLogger(SERVICE, o_stdout=True)
LOCK = threading.Lock()
INJECTOR: FaultInjector | None = None


def injector() -> FaultInjector:
    """Lazily construct the injector so import never touches Docker."""
    global INJECTOR
    if INJECTOR is None:
        INJECTOR = build_injector()
    return INJECTOR


def require_token(token: str | None) -> None:
    """Reject calls without the injector token."""
    if not TOKEN or token != TOKEN:
        raise HTTPException(status_code=401, detail="invalid injector token")


@app.post("/inject")
def inject(request: InjectRequest, x_injector_token: str | None = Header(default=None)):
    """Apply one planned incident."""
    require_token(x_injector_token)
    with LOCK:
        if injector().active_entry is not None:
            raise HTTPException(status_code=409, detail="an incident is already active")
        entry = injector().inject(request.model_dump())
    return {"incident_id": entry.incident_id, "started_at": entry.started_at}


@app.post("/clear")
def clear(x_injector_token: str | None = Header(default=None)):
    """Return the sandbox to its healthy baseline."""
    require_token(x_injector_token)
    with LOCK:
        entry = injector().clear_all()
    return {"cleared": entry.incident_id if entry else None}


@app.get("/health")
def health():
    """Liveness check."""
    return {"status": "ok"}


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
