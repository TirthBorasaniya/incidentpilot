"""Construction of the evidence-first incident graph."""

from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from incidentpilot.graph.budget import is_exhausted
from incidentpilot.graph.nodes.approval import (
    execute,
    post_approval_card,
    record_approval,
    request_approval,
    route_after_approval,
    route_after_propose,
    verify,
)
from incidentpilot.graph.nodes.decide import diagnose, propose
from incidentpilot.graph.nodes.evidence import gather_evidence, summarize_evidence
from incidentpilot.graph.nodes.ingest import ingest
from incidentpilot.graph.nodes.reasoning import hypothesize, retrieve, test_hypotheses
from incidentpilot.graph.nodes.report import report
from incidentpilot.graph.state import IncidentState

# ============= Constants =============

INVESTIGATION_ORDER_LIST = [
    "gather_evidence",
    "summarize_evidence",
    "hypothesize",
    "retrieve",
    "test_hypotheses",
    "diagnose",
]
# nodes that query metrics, logs or runbooks; the others only ask the model
TOOL_NODES_SET = frozenset({"gather_evidence", "retrieve", "test_hypotheses"})


def budget_exhausted(state: dict, config: RunnableConfig) -> dict:
    """Record why the investigation stopped early, so the proposal escalates."""
    budget = state["budget"]
    return {
        "escalation_reason": (
            f"budget exhausted after {budget['tool_calls_used']} tool calls and "
            f"{budget['tokens_used']} tokens; escalating with the evidence gathered so far"
        )
    }


def next_node_for(node: str) -> str:
    """One-line helper returning the node after an investigation node."""
    position = INVESTIGATION_ORDER_LIST.index(node)
    return INVESTIGATION_ORDER_LIST[position + 1] if node != "diagnose" else "propose"


def route_after(node: str):
    """
    Build the router that follows an investigation node.

    Parameters
    ----------
    node : str
        Node the router follows.

    Returns
    -------
    router : Callable
        Returns the next node, `budget_exhausted` when a limit is hit, or `report` when
        ingest accepted no alert.
    """
    next_node = next_node_for(node)

    def router(state: dict) -> str:
        if not state.get("alerts"):
            return "report"
        if node != "diagnose" and is_exhausted(state["budget"], next_node in TOOL_NODES_SET):
            return "budget_exhausted"
        return next_node

    return router


def add_investigation(builder: Any) -> None:
    """Add ingest through propose with budget routing."""
    builder.add_node("ingest", ingest)
    builder.add_node("gather_evidence", gather_evidence)
    builder.add_node("summarize_evidence", summarize_evidence)
    builder.add_node("hypothesize", hypothesize)
    builder.add_node("retrieve", retrieve)
    builder.add_node("test_hypotheses", test_hypotheses)
    builder.add_node("diagnose", diagnose)
    builder.add_node("budget_exhausted", budget_exhausted)
    builder.add_node("propose", propose)

    builder.add_edge(START, "ingest")
    builder.add_conditional_edges(
        "ingest",
        lambda state: "gather_evidence" if state.get("alerts") else "report",
        ["gather_evidence", "report"],
    )
    for node in INVESTIGATION_ORDER_LIST:
        targets_list = [next_node_for(node), "budget_exhausted", "report"]
        builder.add_conditional_edges(node, route_after(node), targets_list)
    builder.add_edge("budget_exhausted", "propose")


def build_graph(checkpointer=None, o_approval: bool = True):
    """
    Compile the full graph: investigation, proposal, approval with `interrupt()`,
    execution, verification and report.

    Parameters
    ----------
    checkpointer : BaseCheckpointSaver | None
        Checkpointer; required when `o_approval` is True, because the approval node
        interrupts.
    o_approval : bool
        When False the graph ends after the proposal (replay and benchmark runs, which
        never post cards or execute); the proposal still goes through `report`.

    Returns
    -------
    graph : CompiledStateGraph
        Compiled graph.
    """
    builder: Any = StateGraph(IncidentState)
    add_investigation(builder)
    builder.add_node("report", report)
    if o_approval:
        builder.add_node("post_approval_card", post_approval_card)
        builder.add_node("request_approval", request_approval)
        builder.add_node("record_approval", record_approval)
        builder.add_node("execute", execute)
        builder.add_node("verify", verify)
        builder.add_conditional_edges(
            "propose", route_after_propose, ["post_approval_card", "report"]
        )
        builder.add_edge("post_approval_card", "request_approval")
        builder.add_edge("request_approval", "record_approval")
        builder.add_conditional_edges(
            "record_approval", route_after_approval, ["execute", "report"]
        )
        builder.add_edge("execute", "verify")
        builder.add_edge("verify", "report")
    else:
        builder.add_edge("propose", "report")
    builder.add_edge("report", END)
    return builder.compile(checkpointer=checkpointer)


def build_proposal_graph(checkpointer=None):
    """
    Compile the graph used for proposals that arrive from outside the investigation, such
    as MCP clients: it starts at the approval card, so execution still requires a human
    approval in Slack.

    Parameters
    ----------
    checkpointer : BaseCheckpointSaver | None
        Checkpointer shared with the main graph, so the Slack handler can resume it.

    Returns
    -------
    graph : CompiledStateGraph
        Compiled graph.
    """
    builder: Any = StateGraph(IncidentState)
    builder.add_node("post_approval_card", post_approval_card)
    builder.add_node("request_approval", request_approval)
    builder.add_node("record_approval", record_approval)
    builder.add_node("execute", execute)
    builder.add_node("verify", verify)
    builder.add_node("report", report)
    builder.add_edge(START, "post_approval_card")
    builder.add_edge("post_approval_card", "request_approval")
    builder.add_edge("request_approval", "record_approval")
    builder.add_conditional_edges("record_approval", route_after_approval, ["execute", "report"])
    builder.add_edge("execute", "verify")
    builder.add_edge("verify", "report")
    builder.add_edge("report", END)
    return builder.compile(checkpointer=checkpointer)
