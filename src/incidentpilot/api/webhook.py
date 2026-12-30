"""FastAPI application exposing the Alertmanager webhook receiver and the incident API."""

import logging
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from incidentpilot.api.admin import router as admin_router
from incidentpilot.api.auth import WebhookGuardMiddleware
from incidentpilot.api.models import AlertmanagerWebhookPayload
from incidentpilot.api.runtime import AppRuntime
from incidentpilot.common import status as status_module
from incidentpilot.common.audit import (
    get_incident,
    init_db,
    list_incidents,
    log_incident,
    log_webhook,
    update_incident_fields,
    write_audit,
)
from incidentpilot.common.jsonlog import configure_logging
from incidentpilot.common.settings import get_settings, secret_value
from incidentpilot.graph.approvals import start_background_checks
from incidentpilot.graph.correlation import load_topology, open_incidents, plan_incidents
from incidentpilot.tools.slack import build_slack_app

logger = logging.getLogger(__name__)

# ============= Application =============


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize logging, the database, the runtime, Slack Socket Mode and the background
    checks on approvals and interrupted runs."""
    settings = get_settings()
    configure_logging("incidentpilot-api")
    init_db(settings.db_path)
    runtime = AppRuntime(settings)
    runtime.tracer.check_auth()
    app.state.runtime = runtime
    stop_checks = start_background_checks(runtime.approvals)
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
    stop_checks.set()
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
    """
    Receive an Alertmanager payload, attach each alert to an open incident or open a new one,
    and dispatch the agent for every new incident in the background.
    """
    runtime = request.app.state.runtime
    received_dt = datetime.now(UTC)
    received_at = received_dt.isoformat()
    source = request.client.host if request.client else None
    firing_list = [item for item in payload.alerts if item.status == "firing"]
    if not firing_list:
        log_webhook(payload.model_dump(mode="json"), received_at, source, None)
        return JSONResponse(status_code=202, content={"status": "ignored", "incident_ids": []})

    topology = load_topology()
    window_start = (received_dt - timedelta(seconds=topology.group_window_seconds)).isoformat()
    open_list = open_incidents(
        list_incidents(since_iso=window_start), status_module.CLOSED_STATUSES
    )
    legacy_mode = runtime.settings.graph_mode == "legacy"
    groups_list = plan_incidents(
        open_list,
        [item.model_dump(mode="json") for item in firing_list]
        if not legacy_mode
        else [firing_list[0].model_dump(mode="json")],
        received_dt,
        topology,
    )

    incident_ids_list: list[str] = []
    for group in groups_list:
        subset = {**payload.model_dump(mode="json"), "alerts": group.alerts_list}
        if group.incident_id is not None:
            attach_to_incident(group, subset, received_at, source)
            incident_ids_list.append(group.incident_id)
            continue
        incident_id = str(uuid.uuid4())
        incident_ids_list.append(incident_id)
        first = group.alerts_list[0]
        log_webhook(subset, received_at, source, incident_id)
        log_incident(
            incident_id=incident_id,
            alert_name=first["labels"].get("alertname", "unknown"),
            labels_dict=first["labels"],
            annotations_dict=first["annotations"],
            first_alert_at=received_at,
            services_list=sorted(group.services_set),
            alerts_list=[
                {"alertname": item["labels"].get("alertname"), "received_at": received_at}
                for item in group.alerts_list
            ],
        )
        if legacy_mode:
            background_tasks.add_task(runtime.run_legacy, incident_id, firing_list[0])
        else:
            alerts_raw_list = [{**item, "received_at": received_at} for item in group.alerts_list]
            background_tasks.add_task(
                runtime.run_incident, incident_id, alerts_raw_list, topology.dispatch_hold_seconds
            )

    return JSONResponse(
        status_code=202,
        content={
            "status": "received",
            "incident_id": incident_ids_list[0],
            "incident_ids": incident_ids_list,
        },
    )


def attach_to_incident(group, subset: dict, received_at: str, source: str | None) -> None:
    """
    Attach arriving alerts to an existing incident: log the webhook under it, extend its
    services and alerts, and write an audit row.

    Parameters
    ----------
    group : IncidentGroup
        Group naming the incident and holding the arriving alerts.
    subset : dict
        Webhook payload restricted to the alerts of this group.
    received_at : str
        ISO arrival time.
    source : str | None
        Client address.
    """
    incident = get_incident(group.incident_id)
    log_webhook(subset, received_at, source, group.incident_id)
    if incident is None:
        return
    arrivals_list = [
        {"alertname": item["labels"].get("alertname"), "received_at": received_at}
        for item in group.alerts_list
    ]
    update_incident_fields(
        group.incident_id,
        services=sorted(group.services_set),
        alerts=[*(incident.get("alerts") or []), *arrivals_list],
    )
    write_audit(group.incident_id, "alert_joined", detail={"alerts": arrivals_list})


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
