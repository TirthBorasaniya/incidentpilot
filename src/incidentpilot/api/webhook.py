"""FastAPI application exposing the Alertmanager webhook receiver and the incident API."""

import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from incidentpilot.api.models import AlertmanagerWebhookPayload, AlertModel
from incidentpilot.common.audit import (
    get_incident,
    init_db,
    list_incidents,
    log_incident,
    log_webhook,
    update_incident_fields,
)
from incidentpilot.common.cache import DiskCache
from incidentpilot.common.jsonlog import configure_logging
from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.settings import get_settings, secret_value
from incidentpilot.common.tracing import LangfuseCallbackAdapter, Tracer
from incidentpilot.graph.build import build_graph
from incidentpilot.graph.legacy import run_legacy_graph
from incidentpilot.graph.runtime import build_live_deps
from incidentpilot.tools.context import default_tool_context, use_tool_context

logger = logging.getLogger(__name__)

# ============= Application =============


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize logging, the database, and tracing on startup."""
    settings = get_settings()
    configure_logging("incidentpilot-api")
    init_db(settings.db_path)
    app.state.tracer = Tracer(
        settings.langfuse_public_key,
        secret_value(settings.langfuse_secret_key),
        settings.langfuse_host,
    )
    app.state.tracer.check_auth()
    app.state.llm_cache = DiskCache(settings.llm_cache_dir)
    app.state.graph = build_graph()
    yield
    app.state.tracer.flush()


app = FastAPI(lifespan=lifespan)


def run_agent(app_state, incident_id: str, alert: AlertModel) -> None:
    """
    Invoke the original graph for one alert and persist run metrics.

    Parameters
    ----------
    app_state : State
        FastAPI application state holding the tracer and the LLM cache.
    incident_id : str
        Unique identifier for the incident.
    alert : AlertModel
        The Alertmanager alert to diagnose.
    """
    settings = get_settings()
    trace = app_state.tracer.trace("incident-legacy", incident_id)
    tool_context = default_tool_context()
    # one client per incident so usage counters are per incident; the cache is shared
    llm_client = LLMClient(
        secret_value(settings.groq_api_key), app_state.llm_cache, o_offline=settings.o_llm_offline
    )
    started_monotonic = time.monotonic()

    try:
        with use_tool_context(tool_context):
            final_state = run_legacy_graph(
                incident_id,
                alert.labels,
                alert.annotations,
                llm_client,
                settings.groq_model,
                callbacks_list=[LangfuseCallbackAdapter(trace)],
            )
    # a background task has no caller to propagate to, so record the failure on the incident
    except Exception as error:  # noqa: BLE001
        logger.exception("agent run failed", extra={"incident_id": incident_id})
        update_incident_fields(incident_id, status="failed", metrics_json={"error": str(error)})
        return
    finally:
        app_state.tracer.flush()

    update_incident_fields(
        incident_id,
        metrics_json={
            "model": settings.groq_model,
            "duration_seconds": time.monotonic() - started_monotonic,
            "malformed_count": final_state.get("malformed_count", 0),
            "llm_stats": vars(llm_client.stats).copy(),
        },
    )


def run_evidence_graph(app_state, incident_id: str, alerts_raw_list: list[dict]) -> None:
    """
    Run the evidence-first graph for one alert group and persist run metrics.

    Parameters
    ----------
    app_state : State
        FastAPI application state holding the tracer, LLM cache and compiled graph.
    incident_id : str
        Incident id.
    alerts_raw_list : list[dict]
        Alerts of the group, each with `received_at`.
    """
    settings = get_settings()
    trace = app_state.tracer.trace("incident", incident_id)
    deps = build_live_deps(settings, app_state.llm_cache, trace=trace)
    started_monotonic = time.monotonic()
    try:
        with use_tool_context(deps.tool_context):
            app_state.graph.invoke(
                {"incident_id": incident_id, "alerts_raw": alerts_raw_list},
                config={"configurable": {"deps": deps}},
            )
    # a background task has no caller to propagate to, so record the failure on the incident
    except Exception as error:  # noqa: BLE001
        logger.exception("agent run failed", extra={"incident_id": incident_id})
        update_incident_fields(incident_id, status="failed", metrics_json={"error": str(error)})
        return
    finally:
        app_state.tracer.flush()

    update_incident_fields(
        incident_id,
        metrics_json={
            "model": settings.groq_model,
            "duration_seconds": time.monotonic() - started_monotonic,
            "llm_stats": vars(deps.llm_client.stats).copy(),
        },
    )


@app.post("/webhook/alert", status_code=202)
async def receive_alert(
    payload: AlertmanagerWebhookPayload, request: Request, background_tasks: BackgroundTasks
):
    """Receive an Alertmanager webhook payload and dispatch the agent in the background."""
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

    if get_settings().graph_mode == "legacy":
        background_tasks.add_task(run_agent, request.app.state, incident_id, alert)
    else:
        alerts_raw_list = [
            {**item.model_dump(mode="json"), "received_at": received_at}
            for item in payload.alerts
            if item.status == "firing"
        ]
        background_tasks.add_task(
            run_evidence_graph, request.app.state, incident_id, alerts_raw_list
        )

    return JSONResponse(status_code=202, content={"status": "received", "incident_id": incident_id})


@app.get("/incidents")
async def list_incidents_endpoint(since: str | None = None, status: str | None = None):
    """List incidents whose first alert arrived at or after `since`."""
    return list_incidents(since_iso=since, status=status)


@app.get("/incidents/{incident_id}")
async def get_incident_endpoint(incident_id: str):
    """Return the incident record from SQLite."""
    incident = get_incident(incident_id)

    if incident is None:
        raise HTTPException(status_code=404, detail="Incident not found")

    return incident


@app.get("/health")
async def health():
    """Return a simple liveness confirmation."""
    return {"status": "ok"}
