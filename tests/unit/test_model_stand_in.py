"""Tests of the stand-in that answers in place of the model during a rehearsal."""

import groq
import pytest
from fastapi.testclient import TestClient

from incidentpilot.common.audit import init_db, log_incident
from incidentpilot.graph.build import build_graph
from sandbox.model_stand_in.app import TEXT, app, complete
from tests.unit.graph_harness import make_deps, raw_alert

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("alert_name", "service", "runbook_ids", "action"),
    [
        ("ServiceDown", "redis", ["redis-down", "high-error-rate"], "restart_service"),
        ("ModelDriftDetected", "drift-monitor", ["model-drift"], "escalate"),
        ("DriftMonitorStale", "drift-monitor", [], None),
    ],
)
def test_the_agent_accepts_every_answer_at_once(tmp_path, alert_name, service, runbook_ids, action):
    """No reply is repaired and no text comes from the program, so a rehearsal goes the same way as
    a recording with a model that answers well."""
    deps = make_deps(tmp_path, {}, runbook_ids)
    deps.llm_client._completion_fn = lambda **request: complete(request)
    init_db(deps.db_path)
    log_incident("inc-1", alert_name, {}, {}, db_path=deps.db_path)

    state = build_graph(o_approval=False).invoke(
        {"incident_id": "inc-1", "alerts_raw": [raw_alert(alert_name, service)]},
        config={"configurable": {"deps": deps}},
    )

    assert [call["attempts"] for call in state["llm_calls"]] == [1] * len(state["llm_calls"])
    assert state["diagnosis"]["fallback"] is False and state["diagnosis"]["summary"] == TEXT
    assert state["diagnosis"]["root_alert"] == alert_name
    assert action is None or state["proposal"]["action"] == action


def test_the_answer_has_the_format_of_the_groq_api():
    """The library of the agent reads it from the same address below the base URL."""
    client = groq.Groq(
        api_key="stand-in", base_url="http://testserver", http_client=TestClient(app)
    )

    response = client.chat.completions.create(
        model="openai/gpt-oss-20b",
        messages=[
            {"role": "user", "content": 'matching this JSON schema:\n{"title": "TestPlan"}'},
        ],
    )

    assert response.choices[0].message.content.startswith('{"checks"')
    assert response.usage.total_tokens > 0
