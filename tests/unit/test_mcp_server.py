"""Tests for the MCP server: tool listing, read-only validation, and proposal-only
remediation that executes only after an approval through the shared resume path."""

import asyncio
import json
import sqlite3

import httpx
import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from incidentpilot.common import status
from incidentpilot.common.audit import get_incident, init_db, log_incident, update_incident_fields
from incidentpilot.graph.approvals import ApprovalService
from incidentpilot.graph.build import build_graph, build_proposal_graph
from incidentpilot.graph.deps import GraphDeps
from incidentpilot.mcp_server import McpBackend, create_server
from incidentpilot.tools.context import ToolContext
from incidentpilot.tools.logs import FileLogReader
from tests.unit.graph_harness import FakeRetriever, prometheus_transport
from tests.unit.test_approval_flow import FakeSlackClient

pytestmark = pytest.mark.unit

EXPECTED_TOOLS = {
    "query_promql",
    "search_runbooks",
    "get_logs",
    "get_incident",
    "propose_remediation",
}


class FakeExecutor:
    def __init__(self):
        self.calls_list = []

    def execute(self, *args, **kwargs):
        self.calls_list.append(args)
        return {"ok": True, "action": args[1], "params": args[2]}


@pytest.fixture
def mcp_setup(tmp_path, monkeypatch):
    from incidentpilot.tools.slack import SlackNotifier

    # FastMCP's settings read a .env file from the working directory
    monkeypatch.chdir(tmp_path)

    db_path = tmp_path / "incidents.db"
    init_db(db_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "model-server.jsonl").write_text(
        json.dumps({"ts": "2099-01-01T00:00:00Z", "event": "x"}) + "\n"
    )
    checkpointer = SqliteSaver(sqlite3.connect(tmp_path / "cp.db", check_same_thread=False))
    slack = FakeSlackClient()
    executor = FakeExecutor()

    def deps_for(_incident_id=None):
        return GraphDeps(
            llm_client=None,
            retriever=None,
            tool_context=ToolContext("http://p", None),
            runbook_dict={},
            notifier=SlackNotifier(slack, "#incidents"),
            executor=executor,
            db_path=db_path,
            approver_ids=frozenset({"U1"}),
            verify_timeout_seconds=0,
        )

    proposal_graph = build_proposal_graph(checkpointer)

    def start_proposal(proposal_id, state):
        return proposal_graph.invoke(
            state, config={"configurable": {"thread_id": proposal_id, "deps": deps_for()}}
        )

    backend = McpBackend(
        prometheus_url="http://prometheus.test",
        retriever=FakeRetriever(["redis-down", "memory-leak"]),
        log_reader=FileLogReader(tmp_path / "logs"),
        profile="sandbox",
        db_path=db_path,
        start_proposal=start_proposal,
        prometheus_http=httpx.Client(transport=prometheus_transport()),
    )
    log_incident("inc-1", "ServiceDown", {}, {}, db_path=db_path)
    update_incident_fields(
        "inc-1",
        db_path=db_path,
        status=status.ESCALATED,
        state_json={"alerts": [], "evidence_list": []},
    )
    approvals = ApprovalService(build_graph(checkpointer), deps_for, db_path=db_path)
    return create_server(backend), approvals, executor, slack, db_path


def call(server, name, arguments):
    return asyncio.run(server.call_tool(name, arguments))


def test_lists_exactly_the_five_tools(mcp_setup):
    server = mcp_setup[0]

    assert {tool.name for tool in asyncio.run(server.list_tools())} == EXPECTED_TOOLS


def test_promql_allowlist_applies_to_mcp_clients(mcp_setup):
    server = mcp_setup[0]

    assert "result" in str(call(server, "query_promql", {"expr": "up", "range_minutes": 0}))
    with pytest.raises(Exception, match="allowlist"):
        call(server, "query_promql", {"expr": "node_secret_metric"})


def test_logs_use_the_same_allowlist(mcp_setup):
    server = mcp_setup[0]

    assert "event" in str(call(server, "get_logs", {"service": "model-server", "limit": 5}))
    with pytest.raises(Exception, match="unknown service"):
        call(server, "get_logs", {"service": "../../etc/passwd"})


def test_search_and_incident_reads(mcp_setup):
    server = mcp_setup[0]

    assert "redis-down" in str(call(server, "search_runbooks", {"query": "redis is down", "k": 2}))
    assert "inc-1" in str(call(server, "get_incident", {"incident_id": "inc-1"}))


def test_propose_creates_a_card_and_never_executes(mcp_setup):
    server, approvals, executor, slack, db_path = mcp_setup

    result = call(
        server,
        "propose_remediation",
        {"incident_id": "inc-1", "action": "restart_service", "params": {"service": "redis"}},
    )
    proposal_id = (
        json.loads(result[0][0].text)["proposal_id"] if isinstance(result, tuple) else None
    )
    proposal_id = proposal_id or next(
        json.loads(item.text)["proposal_id"]
        for item in (result if isinstance(result, list) else result[0])
    )

    assert get_incident(proposal_id, db_path=db_path)["status"] == status.AWAITING_APPROVAL
    assert executor.calls_list == []
    assert any(
        "approve_action" in json.dumps(call_kwargs.get("blocks"))
        for _, call_kwargs in slack.calls_list
    )

    approvals.resume(proposal_id, "approve", "U1")
    assert executor.calls_list[0][1:3] == ("restart_service", {"service": "redis"})


def test_propose_rejects_non_allowlisted_actions(mcp_setup):
    server, _, executor, _, _ = mcp_setup

    with pytest.raises(Exception, match="allowlist"):
        call(
            server,
            "propose_remediation",
            {"incident_id": "inc-1", "action": "delete_pod", "params": {}},
        )
    with pytest.raises(Exception, match="outside"):
        call(
            server,
            "propose_remediation",
            {
                "incident_id": "inc-1",
                "action": "scale_service",
                "params": {"service": "model-server", "replicas": 30},
            },
        )
    assert executor.calls_list == []
