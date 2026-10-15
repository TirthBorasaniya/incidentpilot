"""FastAPI application exposing the Alertmanager webhook receiver and the incident API."""

import logging
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from incidentpilot.api.admin import router as admin_router
from incidentpilot.api.auth import WebhookGuardMiddleware
from incidentpilot.api.models import AlertmanagerWebhookPayload
from incidentpilot.api.runtime import AppRuntime
from incidentpilot.common.audit import (
    get_incident,
    init_db,
    list_incidents,
    log_incident,
    log_webhook,
)
from incidentpilot.common.jsonlog import configure_logging
from incidentpilot.common.settings import get_settings, secret_value
from incidentpilot.graph.approvals import start_expiry_sweeper
from incidentpilot.tools.slack import build_slack_app

logger = logging.getLogger(__name__)

# ============= Application =============


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize logging, the database, the runtime, Slack Socket Mode and the sweeper."""
    settings = get_settings()
    configure_logging("incidentpilot-api")
    init_db(settings.db_path)
    runtime = AppRuntime(settings)
    runtime.tracer.check_auth()
    app.state.runtime = runtime
    stop_sweeper = start_expiry_sweeper(runtime.approvals)
    socket_handler = None
    app_token = secret_value(settings.slack_app_token)
    bot_token = secret_value(settings.slack_bot_token)
    if app_token and bot_token:
        from slack_bolt.adapter.socket_mode import SocketModeHandler

        slack_app = build_slack_app(bot_token, settings.approver_id_set(), runtime.approvals.resume)
        socket_handler = SocketModeHandler(slack_app, app_token)
        socket_handler.connect()
    else:
        logger.warning("Slack tokens not configured; approvals only through the admin endpoint")
    yield
    stop_sweeper.set()
    if socket_handler is not None:
        socket_handler.close()
    runtime.tracer.flush()


def create_app() -> FastAPI:
    """
    Build the application with the webhook guard installed.

    Returns
    -------
    app : FastAPI
        Application whose `/webhook/*` routes require the shared secret, a body of at most
        `MAX_REQUEST_BYTES`, and at most `RATE_LIMIT_PER_MINUTE` requests per source.
    """
    application = FastAPI(lifespan=lifespan)
    application.add_middleware(WebhookGuardMiddleware, settings=get_settings())
    application.include_router(admin_router)
    application.add_api_route("/webhook/alert", receive_alert, methods=["POST"], status_code=202)
    application.add_api_route("/incidents", list_incidents_endpoint, methods=["GET"])
    application.add_api_route("/incidents/{incident_id}", get_incident_endpoint, methods=["GET"])
    application.add_api_route("/health", health, methods=["GET"])
    return application


async def receive_alert(
    payload: AlertmanagerWebhookPayload, request: Request, background_tasks: BackgroundTasks
):
    """Receive an Alertmanager webhook payload and dispatch the agent in the background."""
    runtime = request.app.state.runtime
    received_at = datetime.now(UTC).isoformat()
    alert = payload.alerts[0]
    incident_id = str(uuid.uuid4())
    source = request.client.host if request.client else None

    log_webhook(payload.model_dump(mode="json"), received_at, source, incident_id)
    log_incident(
        incident_id=incident_id,
        alert_name=alert.labels.get("alertname", "unknown"),
        labels_dict=alert.labels,
        annotations_dict=alert.annotations,
        first_alert_at=received_at,
        services_list=sorted({item.labels.get("service", "") for item in payload.alerts}),
        alerts_list=[
            {"alertname": item.labels.get("alertname"), "received_at": received_at}
            for item in payload.alerts
        ],
    )

    if runtime.settings.graph_mode == "legacy":
        background_tasks.add_task(runtime.run_legacy, incident_id, alert)
    else:
        alerts_raw_list = [
            {**item.model_dump(mode="json"), "received_at": received_at}
            for item in payload.alerts
            if item.status == "firing"
        ]
        background_tasks.add_task(runtime.run_incident, incident_id, alerts_raw_list)

    return JSONResponse(status_code=202, content={"status": "received", "incident_id": incident_id})


async def list_incidents_endpoint(since: str | None = None, status: str | None = None):
    """List incidents whose first alert arrived at or after `since`."""
    return list_incidents(since_iso=since, status=status)


async def get_incident_endpoint(incident_id: str):
    """Return the incident record from SQLite."""
    incident = get_incident(incident_id)

    if incident is None:
        raise HTTPException(status_code=404, detail="Incident not found")

    return incident


async def health():
    """Return a simple liveness confirmation."""
    return {"status": "ok"}


app = create_app()
