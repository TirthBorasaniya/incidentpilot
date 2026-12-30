"""Interrupt and resume with the SQLite checkpointer, approver authorization, execution,
verification, expiry, and the Slack handlers with a fake client."""

import sqlite3
from datetime import UTC, datetime

import httpx
import pytest
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from incidentpilot.common import status
from incidentpilot.common.audit import get_incident, init_db, log_incident, read_audit
from incidentpilot.graph.build import build_graph
from incidentpilot.tools.executor import ActionExecutor
from incidentpilot.tools.slack import (
    APPROVE_ACTION_ID,
    SlackNotifier,
    approval_blocks,
    handle_decision,
)
from tests.unit.graph_harness import make_deps, raw_alert
from tests.unit.test_graph import REPLIES

pytestmark = pytest.mark.unit

APPROVER = "U-APPROVER"


class FakeSlackClient:
    """Records Web API calls."""

    def __init__(self):
        self.calls_list: list[tuple[str, dict]] = []

    def chat_postMessage(self, **kwargs):  # noqa: N802
        self.calls_list.append(("chat_postMessage", kwargs))
        return {"ok": True, "ts": f"ts-{len(self.calls_list)}"}

    def chat_update(self, **kwargs):  # noqa: N802
        self.calls_list.append(("chat_update", kwargs))
        return {"ok": True}

    def chat_postEphemeral(self, **kwargs):  # noqa: N802
        self.calls_list.append(("chat_postEphemeral", kwargs))
        return {"ok": True}


class FakeBackend:
    """Records executed operations."""

    def __init__(self):
        self.operations_list: list[tuple] = []

    def restart_service(self, service):
        self.operations_list.append(("restart_service", service))
        return {"restarted": [service]}

    def scale_service(self, service, replicas):
        self.operations_list.append(("scale_service", service, replicas))
        return {}

    def rollback_model(self):
        self.operations_list.append(("rollback_model",))
        return {}

    def set_retraining_paused(self, o_paused):
        self.operations_list.append(("paused", o_paused))
        return {}


@pytest.fixture
def flow(tmp_path):
    """A graph with a checkpointer, fake Slack, fake backend and instant verification."""
    slack_client = FakeSlackClient()
    backend = FakeBackend()
    deps = make_deps(
        tmp_path,
        REPLIES,
        ["feature-pipeline-stalled"],
        values={"sandbox_feature_store_last_update_timestamp_seconds": "0"},
        notifier=SlackNotifier(slack_client, "#incidents", "S-ONCALL"),
        approver_ids=frozenset({APPROVER}),
        verify_poll_seconds=0,
        verify_timeout_seconds=5,
    )
    deps.executor = ActionExecutor(backend, db_path=deps.db_path)
    init_db(deps.db_path)
    log_incident("inc-1", "FeatureStalenessHigh", {}, {}, db_path=deps.db_path)
    connection = sqlite3.connect(tmp_path / "checkpoints.db", check_same_thread=False)
    graph = build_graph(checkpointer=SqliteSaver(connection))
    config = {"configurable": {"thread_id": "inc-1", "deps": deps}}
    graph.invoke(
        {"incident_id": "inc-1", "alerts_raw": [raw_alert("FeatureStalenessHigh", "model-server")]},
        config=config,
    )
    return graph, config, deps, slack_client, backend, tmp_path


def resume(graph, config, decision, user_id=APPROVER):
    decided_at = datetime.now(UTC).isoformat()
    return graph.invoke(
        Command(resume={"decision": decision, "user_id": user_id, "ts": decided_at}),
        config=config,
    )


def test_graph_pauses_with_a_card_and_nothing_executed(flow):
    graph, config, deps, slack_client, backend, _ = flow
    snapshot = graph.get_state(config)

    assert snapshot.next == ("request_approval",)
    assert get_incident("inc-1", db_path=deps.db_path)["status"] == status.AWAITING_APPROVAL
    assert slack_client.calls_list[0][0] == "chat_postMessage"
    assert backend.operations_list == []


def test_approve_executes_and_verifies(flow):
    graph, config, deps, _, backend, _ = flow
    # verification sees an empty result once the mock returns no series
    empty_result = {"status": "success", "data": {"resultType": "vector", "result": []}}
    deps.tool_context.prometheus_http = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=empty_result))
    )

    final_state = resume(graph, config, "approve")

    assert backend.operations_list == [("restart_service", "feature-worker")]
    assert final_state["verification"]["recovered"] is True
    assert final_state["status"] == status.RESOLVED
    events_list = [row["event"] for row in read_audit("inc-1", db_path=deps.db_path)]
    started = events_list.index("execution_started")
    assert events_list.index("approval") < started < events_list.index("execution_finished")


def test_unrecovered_verification_is_unresolved(flow):
    graph, config, deps, _, _, _ = flow
    deps.verify_timeout_seconds = 0.05

    final_state = resume(graph, config, "approve")

    assert final_state["verification"]["recovered"] is False
    assert final_state["status"] == status.UNRESOLVED


def test_reject_and_expiry_never_execute(flow):
    graph, config, _, _, backend, _ = flow

    final_state = resume(graph, config, "expired")

    assert backend.operations_list == []
    assert final_state["status"] == status.EXPIRED


def test_unauthorized_resume_is_refused_by_the_graph(flow):
    """Even if a resume bypassed the Slack check, the graph refuses the approver."""
    graph, config, _, _, backend, _ = flow

    final_state = resume(graph, config, "approve", user_id="U-INTRUDER")

    assert backend.operations_list == []
    assert final_state["approval"]["decision"] == "unauthorized"
    assert final_state["status"] == status.REJECTED


def test_pending_approval_survives_a_new_process(flow):
    """A fresh graph and checkpointer over the same file resume the paused run."""
    graph, config, deps, _, backend, tmp_path = flow
    connection = sqlite3.connect(tmp_path / "checkpoints.db", check_same_thread=False)
    fresh_graph = build_graph(checkpointer=SqliteSaver(connection))
    deps.verify_timeout_seconds = 0.05

    resume(fresh_graph, config, "approve")

    assert backend.operations_list == [("restart_service", "feature-worker")]


def test_card_has_buttons_with_incident_id_and_top_evidence():
    state = {
        "incident_id": "inc-9",
        "alerts": [{"alertname": "ServiceDown"}],
        "evidence_list": [{"evidence_id": f"ev-{i}", "summary": f"s{i}"} for i in range(1, 6)],
        "diagnosis": {"summary": "redis down", "claims": [{"text": "x", "evidence_ids": ["ev-4"]}]},
        "proposal": {"action": "restart_service", "params": {"service": "redis"}, "rationale": "r"},
    }

    blocks = approval_blocks(state, "restart redis")
    actions = blocks[-1]["elements"]

    assert [button["action_id"] for button in actions] == ["approve_action", "reject_action"]
    assert all(button["value"] == "inc-9" for button in actions)
    evidence_text = blocks[3]["text"]["text"]
    assert evidence_text.index("ev-4") < evidence_text.index("ev-1") and "ev-5" not in evidence_text


def test_slack_handler_authorizes_before_resuming():
    client = FakeSlackClient()
    resumed_list: list[tuple] = []
    body = {
        "user": {"id": "U-NOBODY"},
        "actions": [{"action_id": APPROVE_ACTION_ID, "value": "inc-1"}],
        "channel": {"id": "C1"},
        "message": {"ts": "1.0"},
    }

    outcome = handle_decision(
        body,
        "approve",
        frozenset({APPROVER}),
        lambda *a: resumed_list.append(a),
        client,
        run_async=lambda job: job(),
    )
    assert outcome == "unauthorized" and resumed_list == []
    assert client.calls_list[0][0] == "chat_postEphemeral"

    body["user"]["id"] = APPROVER
    outcome = handle_decision(
        body,
        "approve",
        frozenset({APPROVER}),
        lambda *a: resumed_list.append(a),
        client,
        run_async=lambda job: job(),
    )
    assert outcome == "resumed"
    assert resumed_list[0][:3] == ("inc-1", "approve", APPROVER)
