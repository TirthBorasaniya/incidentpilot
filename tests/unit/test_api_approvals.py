"""Tests for the webhook API, the admin approval endpoint, and the approval service."""

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from incidentpilot.api.runtime import AppRuntime
from incidentpilot.common import status
from incidentpilot.common.audit import (
    get_incident,
    init_db,
    log_incident,
    reserve_action,
    update_incident_fields,
)
from incidentpilot.common.llm_client import LLMRateLimitError
from incidentpilot.graph.approvals import ApprovalError, ApprovalService
from incidentpilot.graph.correlation import load_topology
from tests.unit.graph_harness import raw_alert

pytestmark = pytest.mark.unit


@pytest.fixture
def api(tmp_path, monkeypatch):
    for key, value in {
        "DB_PATH": tmp_path / "incidents.db",
        "CHECKPOINT_DB_PATH": tmp_path / "checkpoints.db",
        "LLM_CACHE_DIR": tmp_path / "cache",
        "ADMIN_TOKEN": "admin-secret",
        "WEBHOOK_TOKEN": "hook-secret",
        "SLACK_BOT_TOKEN": "",
        "SLACK_APP_TOKEN": "",
    }.items():
        monkeypatch.setenv(key, str(value))
    from incidentpilot.api.webhook import create_app

    app = create_app()
    with TestClient(app) as client:
        runtime = app.state.runtime
        runtime.started_list = []
        monkeypatch.setattr(
            runtime,
            "run_incident",
            lambda incident_id, alerts, hold: runtime.started_list.append(
                (incident_id, alerts, hold)
            ),
        )
        yield client, runtime


def payload(alerts):
    return {
        "version": "4",
        "groupKey": "g",
        "truncatedAlerts": 0,
        "status": "firing",
        "receiver": "incidentpilot",
        "groupLabels": {},
        "commonLabels": {},
        "commonAnnotations": {},
        "externalURL": "http://am",
        "alerts": [
            {key: value for key, value in alert.items() if key != "received_at"} for alert in alerts
        ],
    }


def test_webhook_records_the_payload_and_dispatches_all_alerts(api):
    client, runtime = api
    alerts = [raw_alert("ServiceDown", "redis"), raw_alert("ServingErrorRateHigh", "model-server")]

    response = client.post(
        "/webhook/alert", json=payload(alerts), headers={"X-IncidentPilot-Token": "hook-secret"}
    )

    assert response.status_code == 202
    incident_id = response.json()["incident_id"]
    assert get_incident(incident_id)["services"] == ["model-server", "redis"]
    dispatched_id, dispatched_alerts, hold = runtime.started_list[0]
    assert dispatched_id == incident_id and len(dispatched_alerts) == 2
    assert hold == load_topology().dispatch_hold_seconds
    assert all("received_at" in alert for alert in dispatched_alerts)


def test_admin_approval_requires_token_and_pending_state(api):
    client, runtime = api
    log_incident("inc-1", "X", {}, {})
    resumed = []
    runtime.approvals.resume = lambda *args: resumed.append(args)

    assert (
        client.post(
            "/admin/approvals/inc-1", json={"decision": "approve", "user_id": "U"}
        ).status_code
        == 401
    )
    wrong = client.post(
        "/admin/approvals/inc-1",
        json={"decision": "approve", "user_id": "U"},
        headers={"X-Admin-Token": "admin-secret"},
    )
    assert wrong.status_code == 409

    update_incident_fields("inc-1", status=status.AWAITING_APPROVAL)
    accepted = client.post(
        "/admin/approvals/inc-1",
        json={"decision": "approve", "user_id": "U"},
        headers={"X-Admin-Token": "admin-secret"},
    )
    time.sleep(0.1)
    assert accepted.status_code == 202 and resumed[0][:3] == ("inc-1", "approve", "U")


def test_a_late_reject_stops_an_action_that_has_not_started(api):
    client, _ = api

    def reject(incident_id):
        return client.post(
            f"/admin/approvals/{incident_id}",
            json={"decision": "reject", "user_id": "U"},
            headers={"X-Admin-Token": "admin-secret"},
        )

    for incident_id in ("approved", "acting"):
        log_incident(incident_id, "X", {}, {})
        update_incident_fields(incident_id, status=status.EXECUTING)
    reserve_action("acting")

    answers = [reject("approved"), reject("approved"), reject("acting")]

    assert [answer.status_code for answer in answers] == [409, 409, 409]
    details_list = [answer.json()["detail"] for answer in answers]
    assert "before the action started" in details_list[0]
    assert "already rejected" in details_list[1]
    assert "already started" in details_list[2]


def test_a_used_up_model_limit_is_stored_with_the_wait_that_it_needs(tmp_path, monkeypatch):
    """Whoever started the incident can tell a limit from a fault, and knows when to try again."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "incidents.db"))
    monkeypatch.setenv("CHECKPOINT_DB_PATH", str(tmp_path / "checkpoints.db"))
    monkeypatch.setenv("LLM_CACHE_DIR", str(tmp_path / "cache"))
    init_db(tmp_path / "incidents.db")
    runtime = AppRuntime()

    def invoke(*_, **__):
        raise LLMRateLimitError("no requests left today", 864.0)

    runtime.graph = SimpleNamespace(invoke=invoke)
    log_incident("inc-1", "X", {}, {})
    runtime.run_incident("inc-1", [])
    incident = get_incident("inc-1")

    assert incident["status"] == status.FAILED
    assert incident["metrics_json"]["retry_after_seconds"] == 864.0
    assert "no requests left" in incident["metrics_json"]["error"]


class RecordingGraph:
    """Records resumes; every thread waits for a decision."""

    def __init__(self):
        self.invocations = []

    def get_state(self, config):
        return SimpleNamespace(next=("request_approval",))

    def invoke(self, command, config, durability):
        assert durability == "sync"
        self.invocations.append((command.resume, config["configurable"]["thread_id"]))
        return {"status": "resolved"}


def service(tmp_path):
    from incidentpilot.tools.context import ToolContext

    db_path = tmp_path / "incidents.db"
    init_db(db_path)
    graph = RecordingGraph()

    def deps_factory(incident_id):
        return SimpleNamespace(tool_context=ToolContext("http://p", None))

    return ApprovalService(graph, deps_factory, db_path=db_path), graph, db_path


def test_resume_refuses_incidents_not_awaiting_approval(tmp_path):
    approvals, graph, db_path = service(tmp_path)
    log_incident("inc-1", "X", {}, {}, db_path=db_path)

    with pytest.raises(ApprovalError):
        approvals.resume("inc-1", "approve", "U")
    with pytest.raises(ApprovalError):
        approvals.resume("inc-1", "maybe", "U")
    assert graph.invocations == []


def test_expiry_resumes_only_stale_approvals(tmp_path):
    approvals, graph, db_path = service(tmp_path)
    now = datetime(2026, 10, 1, 12, 30, tzinfo=UTC)
    for incident_id, minutes in [("old", 20), ("fresh", 5)]:
        log_incident(incident_id, "X", {}, {}, db_path=db_path)
        update_incident_fields(
            incident_id,
            db_path=db_path,
            status=status.AWAITING_APPROVAL,
            approval_requested_at=(now - timedelta(minutes=minutes)).isoformat(),
        )

    expired = approvals.expire_stale(now)

    assert expired == ["old"]
    assert graph.invocations[0][0]["decision"] == "expired" and graph.invocations[0][1] == "old"
