"""Tests that the webhook receiver joins related alerts to an open incident."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from incidentpilot.api.webhook import receive_alert
from incidentpilot.common.audit import (
    get_incident,
    list_incidents,
    read_audit,
    update_incident_fields,
    webhook_alerts_for_incident,
)
from incidentpilot.graph.correlation import load_topology

pytestmark = pytest.mark.unit


def payload(*alerts: tuple[str, str], status: str = "firing") -> dict:
    return {
        "version": "4",
        "groupKey": "g",
        "truncatedAlerts": 0,
        "status": status,
        "receiver": "incidentpilot-webhook",
        "groupLabels": {},
        "commonLabels": {},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager",
        "alerts": [
            {
                "status": status,
                "labels": {"alertname": name, "service": service, "severity": "critical"},
                "annotations": {"summary": f"{name} on {service}"},
                "startsAt": "2026-10-01T12:00:00Z",
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus/graph",
                "fingerprint": f"fp-{name}-{service}",
            }
            for name, service in alerts
        ],
    }


@pytest.fixture
def client(db_path):
    """The receiver route over a recording runtime; background tasks run after each call."""
    dispatched_list: list[dict] = []
    runtime = SimpleNamespace(
        settings=SimpleNamespace(graph_mode="evidence_first"),
        run_incident=lambda incident_id, alerts, hold: dispatched_list.append(
            {"incident_id": incident_id, "alerts": alerts, "hold": hold}
        ),
        run_legacy=lambda incident_id, alert: dispatched_list.append(
            {"incident_id": incident_id, "legacy_alert": alert.labels["alertname"]}
        ),
    )
    app = FastAPI()
    app.add_api_route("/webhook/alert", receive_alert, methods=["POST"], status_code=202)
    app.state.runtime = runtime
    test_client = TestClient(app)
    test_client.dispatched_list = dispatched_list  # type: ignore[attr-defined]
    return test_client


def post(client, *alerts, status="firing"):
    return client.post("/webhook/alert", json=payload(*alerts, status=status)).json()


def test_a_first_alert_opens_an_incident_and_dispatches_with_the_hold(client):
    """The agent starts after the configured hold so related alerts can join."""
    body = post(client, ("ServingErrorRateHigh", "model-server"))

    assert body["status"] == "received" and len(body["incident_ids"]) == 1
    [dispatch] = client.dispatched_list
    assert dispatch["incident_id"] == body["incident_id"]
    assert dispatch["hold"] == load_topology().dispatch_hold_seconds
    assert [item["labels"]["alertname"] for item in dispatch["alerts"]] == ["ServingErrorRateHigh"]
    incident = get_incident(body["incident_id"])
    assert incident["services"] == ["model-server"]


def test_a_related_alert_in_a_later_webhook_joins_the_open_incident(client):
    """F7 shape: redis down arrives after the serving errors and joins, without a second run."""
    first = post(client, ("ServingErrorRateHigh", "model-server"))
    second = post(client, ("ServiceDown", "redis"))

    assert second["incident_id"] == first["incident_id"]
    assert len(client.dispatched_list) == 1
    incident = get_incident(first["incident_id"])
    assert incident["services"] == ["model-server", "redis"]
    assert [item["alertname"] for item in incident["alerts"]] == [
        "ServingErrorRateHigh",
        "ServiceDown",
    ]
    assert "alert_joined" in [row["event"] for row in read_audit(first["incident_id"])]
    names = [
        alert["labels"]["alertname"] for alert in webhook_alerts_for_incident(first["incident_id"])
    ]
    assert names == ["ServingErrorRateHigh", "ServiceDown"]


def test_an_unrelated_alert_opens_its_own_incident(client):
    """The drift-monitor distractor does not join the serving-path incident."""
    first = post(client, ("ServingErrorRateHigh", "model-server"))
    second = post(client, ("DriftMonitorStale", "drift-monitor"))

    assert second["incident_id"] != first["incident_id"]
    assert len(client.dispatched_list) == 2 and len(list_incidents()) == 2


def test_related_alerts_of_one_payload_share_one_incident(client):
    """Alerts that arrive in a single webhook group before any incident exists."""
    body = post(client, ("ServiceDown", "redis"), ("ServingErrorRateHigh", "model-server"))

    assert len(body["incident_ids"]) == 1
    assert len(client.dispatched_list[0]["alerts"]) == 2


def test_an_alert_after_the_window_opens_a_new_incident(client):
    """Once the first alert is older than the window, a related alert starts a new incident."""
    first = post(client, ("ServingErrorRateHigh", "model-server"))
    stale = (
        datetime.now(UTC) - timedelta(seconds=load_topology().group_window_seconds + 60)
    ).isoformat()
    update_incident_fields(first["incident_id"], first_alert_at=stale)

    second = post(client, ("ServiceDown", "redis"))

    assert second["incident_id"] != first["incident_id"]


def test_a_closed_incident_is_never_joined(client):
    """An incident that already failed or resolved is not a candidate."""
    first = post(client, ("ServingErrorRateHigh", "model-server"))
    update_incident_fields(first["incident_id"], status="failed")

    second = post(client, ("ServiceDown", "redis"))

    assert second["incident_id"] != first["incident_id"]


def test_resolved_alerts_open_nothing(client):
    """A payload with no firing alert is logged and ignored."""
    body = post(client, ("ServiceDown", "redis"), status="resolved")

    assert body == {"status": "ignored", "incident_ids": []}
    assert client.dispatched_list == [] and list_incidents() == []


def test_legacy_mode_runs_the_original_graph_on_the_first_alert(client):
    """The baseline profile still dispatches the original graph with a single alert."""
    client.app.state.runtime.settings.graph_mode = "legacy"
    post(client, ("ServingErrorRateHigh", "model-server"), ("ServiceDown", "redis"))

    assert client.dispatched_list[0]["legacy_alert"] == "ServingErrorRateHigh"
