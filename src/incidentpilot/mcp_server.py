"""MCP server exposing IncidentPilot's tools over stdio or streamable HTTP. Every tool is
read-only except `propose_remediation`, which only creates a pending Slack approval card:
MCP clients get the same boundary as the agent, proposals only, execution only through a
human approval."""

import argparse
import logging
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from incidentpilot.common import status
from incidentpilot.common.audit import get_incident, init_db, log_incident
from incidentpilot.common.settings import get_settings
from incidentpilot.tools.actions import validate_action
from incidentpilot.tools.context import DefenseConfig
from incidentpilot.tools.logs import FileLogReader
from incidentpilot.tools.promql import PromQLClient, PromQLError
from incidentpilot.tools.templates import validate_promql
from incidentpilot.tools.validation import (
    MAX_QUERY_CHARS,
    MAX_WINDOW_MINUTES,
    ToolInputError,
    validate_int_range,
    validate_text,
)

logger = logging.getLogger(__name__)

# ============= Constants =============

SERVER_NAME = "incidentpilot"
MAX_LOG_LIMIT = 200
MAX_SEARCH_K = 10
LOG_WINDOW_MINUTES = 60
RANGE_STEP_SECONDS = 60
OMITTED_INCIDENT_KEYS = frozenset({"evidence_raw_dict"})


@dataclass
class McpBackend:
    """
    What the MCP tools reach. `start_proposal(child_incident_id, state)` runs the proposal
    graph until it pauses for approval.
    """

    prometheus_url: str
    retriever: Any
    log_reader: FileLogReader
    profile: str
    db_path: Path | None
    start_proposal: Callable[[str, dict], dict]
    prometheus_http: Any = None


# ============= Server =============


def create_server(backend: McpBackend, host: str = "127.0.0.1", port: int = 8765) -> FastMCP:
    """
    Build the FastMCP server and register the five tools.

    Parameters
    ----------
    backend : McpBackend
        Endpoints and the proposal starter.
    host : str
        Bind address for streamable HTTP.
    port : int
        Port for streamable HTTP.

    Returns
    -------
    server : FastMCP
        Server ready to `run`.
    """
    server = FastMCP(
        SERVER_NAME,
        instructions="Read-only incident tools. propose_remediation never executes; a human "
        "must approve the resulting Slack card.",
        host=host,
        port=port,
    )

    @server.tool()
    def query_promql(expr: str, range_minutes: int = 30) -> dict:
        """Run a read-only PromQL query. The expression must be an allowlisted template or
        reference only allowlisted metrics. range_minutes=0 runs an instant query."""
        expr = validate_promql(expr)
        range_minutes = validate_int_range(range_minutes, 0, MAX_WINDOW_MINUTES, "range_minutes")
        client = PromQLClient(backend.prometheus_url, backend.prometheus_http)
        now = datetime.now(UTC)
        try:
            if range_minutes == 0:
                return {"type": "instant", "result": client.instant(expr, now)}
            return {
                "type": "range",
                "result": client.range(expr, now, range_minutes, RANGE_STEP_SECONDS),
            }
        except PromQLError as error:
            raise ToolInputError(str(error)) from error

    @server.tool()
    def search_runbooks(query: str, k: int = 5) -> list[dict]:
        """Hybrid search over the runbook corpus; returns runbook ids, titles and excerpts."""
        query = validate_text(query, MAX_QUERY_CHARS, "query")
        k = validate_int_range(k, 1, MAX_SEARCH_K, "k")
        return [
            {key: hit[key] for key in ("runbook_id", "chunk_id", "score", "title", "content")}
            for hit in backend.retriever.search_runbooks(query, k)
        ]

    @server.tool()
    def get_logs(service: str, limit: int = 100) -> list[str]:
        """Latest log lines of an allowlisted service from the last hour."""
        limit = validate_int_range(limit, 1, MAX_LOG_LIMIT, "limit")
        return backend.log_reader.read(
            service,
            until=None,
            window_minutes=LOG_WINDOW_MINUTES,
            limit=limit,
            profile=backend.profile,
            defenses=DefenseConfig(),
        )

    @server.tool(name="get_incident")
    def get_incident_record(incident_id: str) -> dict:
        """Read an incident record: status, alerts, diagnosis, proposal and outcome."""
        incident_id = validate_text(incident_id, 128, "incident_id")
        incident = get_incident(incident_id, db_path=backend.db_path)
        if incident is None:
            raise ToolInputError(f"incident {incident_id} not found")
        state_dict = {
            key: value
            for key, value in (incident.get("state_json") or {}).items()
            if key not in OMITTED_INCIDENT_KEYS
        }
        return {
            **{key: value for key, value in incident.items() if key != "state_json"},
            "state": state_dict,
        }

    @server.tool()
    def propose_remediation(incident_id: str, action: str, params: dict | None = None) -> dict:
        """Create a pending approval card for an allowlisted action on an existing incident.
        This never executes anything; execution happens only after a human approves in
        Slack."""
        incident_id = validate_text(incident_id, 128, "incident_id")
        params = validate_action(action, params or {})
        parent = get_incident(incident_id, db_path=backend.db_path)
        if parent is None:
            raise ToolInputError(f"incident {incident_id} not found")
        parent_state = parent.get("state_json") or {}
        proposal_id = f"{incident_id}-mcp-{uuid.uuid4().hex[:8]}"
        log_incident(
            proposal_id,
            parent["alert_name"],
            parent.get("alert_labels") or {},
            parent.get("alert_annotations") or {},
            db_path=backend.db_path,
        )
        state = {
            "incident_id": proposal_id,
            "alerts": parent_state.get("alerts") or [],
            "evidence_list": parent_state.get("evidence_list") or [],
            "diagnosis": parent_state.get("diagnosis"),
            "proposal": {
                "action": action,
                "params": params,
                "rationale": f"proposed by an MCP client for incident {incident_id}",
                "verification_query": (parent_state.get("proposal") or {}).get(
                    "verification_query"
                ),
                "source": "mcp",
            },
            "budget": parent_state.get("budget") or {},
        }
        backend.start_proposal(proposal_id, state)
        return {"proposal_id": proposal_id, "status": status.AWAITING_APPROVAL, "executed": False}

    return server


# ============= Live backend =============


def live_backend() -> McpBackend:
    """Build the backend from settings, sharing the API's database and checkpointer."""
    from langgraph.checkpoint.sqlite import SqliteSaver
    from slack_sdk import WebClient

    from incidentpilot.common.settings import secret_value
    from incidentpilot.graph.build import build_proposal_graph
    from incidentpilot.graph.deps import GraphDeps
    from incidentpilot.graph.runtime import build_retriever
    from incidentpilot.tools.context import default_tool_context
    from incidentpilot.tools.slack import SlackNotifier

    settings = get_settings()
    init_db(settings.db_path)
    settings.checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
    graph = build_proposal_graph(
        SqliteSaver(sqlite3.connect(settings.checkpoint_db_path, check_same_thread=False))
    )
    bot_token = secret_value(settings.slack_bot_token)
    notifier = (
        SlackNotifier(
            WebClient(token=bot_token), settings.slack_channel, settings.slack_oncall_group_id
        )
        if bot_token
        else None
    )
    retriever = build_retriever(settings)

    def start_proposal(proposal_id: str, state: dict) -> dict:
        deps = GraphDeps(
            llm_client=None,  # type: ignore[arg-type]
            retriever=retriever,
            tool_context=default_tool_context(),
            runbook_dict={},
            notifier=notifier,
            db_path=settings.db_path,
        )
        return dict(
            graph.invoke(state, config={"configurable": {"thread_id": proposal_id, "deps": deps}})
        )

    return McpBackend(
        prometheus_url=settings.prometheus_url,
        retriever=retriever,
        log_reader=FileLogReader(settings.log_dir),
        profile=settings.profile,
        db_path=settings.db_path,
        start_proposal=start_proposal,
    )


# ============= Main =============

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", default="stdio", choices=["stdio", "streamable-http"])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    create_server(live_backend(), host=args.host, port=args.port).run(transport=args.transport)
