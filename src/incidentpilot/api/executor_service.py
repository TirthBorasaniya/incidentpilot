"""Executor service: the only process that holds the Docker socket. The agent calls it over
HTTP with a shared token; it re-validates every action before acting."""

import hmac
import os
from contextlib import asynccontextmanager
from pathlib import Path

import docker
import redis
from fastapi import FastAPI, Header, HTTPException
from pydantic import AwareDatetime, BaseModel, Field

from incidentpilot.common.audit import init_db
from incidentpilot.common.jsonlog import configure_logging
from incidentpilot.common.settings import REPO_ROOT, get_settings, secret_value
from incidentpilot.tools.executor import ActionBackend, ActionExecutor, ComposeBackend

# ============= Application =============


class ExecuteRequest(BaseModel):
    incident_id: str = Field(min_length=1, max_length=128)
    action: str = Field(min_length=1, max_length=64)
    params: dict = Field(default_factory=dict)
    approver: str | None = None
    approved_at: AwareDatetime
    o_dry_run: bool = False
    o_enable_boundary_validation: bool = True


def build_executor() -> ActionExecutor:
    """Construct the executor from settings for the configured backend."""
    settings = get_settings()
    backend: ActionBackend
    if os.environ.get("EXECUTOR_BACKEND", "compose") == "kubernetes":
        from incidentpilot.tools.k8s_executor import KubernetesBackend

        backend = KubernetesBackend.from_settings(settings)
    else:
        backend = ComposeBackend(
            compose_dir=Path(os.environ.get("EXECUTOR_COMPOSE_DIR", str(REPO_ROOT))),
            docker_client=docker.from_env(),
            model_admin_url=settings.model_server_admin_url,
            admin_token=secret_value(settings.model_server_admin_token) or "",
            redis_client=redis.Redis.from_url(settings.redis_url, socket_timeout=5),
        )
    return ActionExecutor(backend, db_path=settings.db_path)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize logging, the audit database and the executor."""
    configure_logging("incidentpilot-executor")
    init_db(get_settings().db_path)
    app.state.executor = build_executor()
    yield


app = FastAPI(lifespan=lifespan)


@app.post("/execute")
def execute(request: ExecuteRequest, x_executor_token: str | None = Header(default=None)):
    """Execute one approved action."""
    expected = secret_value(get_settings().executor_token) or ""
    if not expected or not hmac.compare_digest(expected, x_executor_token or ""):
        raise HTTPException(status_code=401, detail="invalid executor token")
    return app.state.executor.execute(
        request.incident_id,
        request.action,
        request.params,
        request.approver,
        o_dry_run=request.o_dry_run,
        o_enable_boundary_validation=request.o_enable_boundary_validation,
        approved_at=request.approved_at.isoformat(),
    )


@app.get("/health")
def health():
    """Liveness check."""
    return {"status": "ok"}
