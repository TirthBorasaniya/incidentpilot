"""Admin endpoints. The approval endpoint calls the same resume path as the Slack handler,
so the evaluation harness exercises the production approval flow. The record endpoint gives the
recorder what the agent stored, so that only the agent's own process opens its database."""

import hmac
import threading

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from incidentpilot.common.audit import (
    get_incident,
    list_incidents,
    list_webhooks,
    read_model_calls,
)
from incidentpilot.common.settings import get_settings, secret_value
from incidentpilot.common.status import AWAITING_APPROVAL
from incidentpilot.graph.approvals import ApprovalError

router = APIRouter(prefix="/admin")


class DecisionRequest(BaseModel):
    decision: str
    user_id: str


def require_admin_token(token: str | None) -> None:
    """Reject requests without the admin token, comparing in constant time."""
    expected = secret_value(get_settings().admin_token) or ""
    if not expected or not hmac.compare_digest(expected, token or ""):
        raise HTTPException(status_code=401, detail="invalid admin token")


@router.post("/approvals/{incident_id}", status_code=202)
def decide(
    incident_id: str,
    request_body: DecisionRequest,
    request: Request,
    x_admin_token: str | None = Header(default=None),
):
    """Resume an incident awaiting approval; execution and verification run in the background.
    A decision that comes too late answers 409 with what it still changed."""
    require_admin_token(x_admin_token)
    incident = get_incident(incident_id)
    runtime = request.app.state.runtime
    if incident is None or incident["status"] != AWAITING_APPROVAL:
        effect = runtime.approvals.late_decision(
            incident_id, request_body.decision, request_body.user_id
        )
        raise HTTPException(status_code=409, detail=effect or "incident is not awaiting approval")

    def job() -> None:
        try:
            runtime.approvals.resume(incident_id, request_body.decision, request_body.user_id)
        except ApprovalError:
            return

    threading.Thread(target=job, daemon=True).start()
    return {"incident_id": incident_id, "decision": request_body.decision, "accepted": True}


@router.get("/record")
def record(start: str, end: str, x_admin_token: str | None = Header(default=None)):
    """Return the webhooks that arrived between two ISO times, the incidents that they opened, and
    the model calls of each incident."""
    require_admin_token(x_admin_token)
    incidents_list = [
        incident
        for incident in list_incidents(since_iso=start)
        if incident["first_alert_at"] <= end
    ]
    return {
        "incidents": incidents_list,
        "model_calls": {
            incident["id"]: read_model_calls(incident["id"]) for incident in incidents_list
        },
        "webhooks": list_webhooks(start, end),
    }
