"""Nodes 9 to 11: post the approval card, pause for a human decision, execute only an
approved action from an authorized approver, and verify recovery against the alert's
verification query.

`post_approval_card` holds every side effect so that `request_approval`, which contains
`interrupt()`, has none before the interrupt: LangGraph re-runs an interrupted node from
its start on resume.
"""

import time
from datetime import UTC, datetime

from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from incidentpilot.common import status
from incidentpilot.graph.deps import graph_deps
from incidentpilot.graph.persist import audit, now_iso, save_state
from incidentpilot.tools.executor import describe_action
from incidentpilot.tools.promql import PromQLClient, PromQLError

# ============= Constants =============

CONSECUTIVE_CLEAR_POLLS = 2


def route_after_propose(state: dict) -> str:
    """Escalations go straight to the report; anything else needs approval."""
    proposal = state.get("proposal") or {}
    return "report" if proposal.get("action") in (None, "escalate") else "post_approval_card"


def route_after_approval(state: dict) -> str:
    """Only an approval leads to execution."""
    return "execute" if (state.get("approval") or {}).get("decision") == "approve" else "report"


# ============= Approval =============


def post_approval_card(state: dict, config: RunnableConfig) -> dict:
    """
    Post the Slack card and mark the incident awaiting approval.

    Parameters
    ----------
    state : dict
        State with `proposal`.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `status`, `slack_thread_ts`, `approval_requested_at`.
    """
    deps = graph_deps(config)
    proposal = state["proposal"]
    dry_run_description = describe_action(proposal["action"], proposal.get("params") or {})
    thread_ts = None
    if deps.notifier is not None:
        thread_ts = deps.notifier.post_approval_card(state, dry_run_description)
    requested_at = now_iso()
    update_dict = {
        "status": status.AWAITING_APPROVAL,
        "slack_thread_ts": thread_ts,
        "approval_requested_at": requested_at,
    }
    audit(
        deps,
        state["incident_id"],
        "approval_requested",
        action=proposal["action"],
        params=proposal.get("params") or {},
        detail={"dry_run": dry_run_description},
    )
    save_state(
        deps,
        {**state, **update_dict},
        status=status.AWAITING_APPROVAL,
        approval_requested_at=requested_at,
    )
    return update_dict


def request_approval(state: dict, config: RunnableConfig) -> dict:
    """
    Pause until a decision arrives through `Command(resume=...)`. No side effects precede
    the interrupt.

    Parameters
    ----------
    state : dict
        State awaiting approval.
    config : RunnableConfig
        Run config.

    Returns
    -------
    update_dict : dict
        `approval` with `{decision, user_id, ts}`; decisions other than approve, reject
        and expired are treated as reject.
    """
    decision_dict = interrupt(
        {"incident_id": state["incident_id"], "proposal": state.get("proposal")}
    )
    decision = (decision_dict or {}).get("decision")
    if decision not in ("approve", "reject", "expired"):
        decision = "reject"
    return {
        "approval": {
            "decision": decision,
            "user_id": (decision_dict or {}).get("user_id"),
            "ts": (decision_dict or {}).get("ts") or datetime.now(UTC).isoformat(),
        }
    }


def record_approval(state: dict, config: RunnableConfig) -> dict:
    """Audit the decision; unauthorized approvers are downgraded to `unauthorized`."""
    deps = graph_deps(config)
    approval = dict(state.get("approval") or {})
    if approval.get("decision") == "approve" and approval.get("user_id") not in deps.approver_ids:
        approval["decision"] = "unauthorized"
    audit(
        deps,
        state["incident_id"],
        "approval",
        approver=approval.get("user_id"),
        result={"decision": approval.get("decision")},
        ts=approval.get("ts"),
    )
    save_state(deps, {**state, "approval": approval})
    return {"approval": approval}


# ============= Execution =============


def execute(state: dict, config: RunnableConfig) -> dict:
    """
    Execute the approved action; refuses unless the decision is approve and the approver
    is authorized, independently of the Slack handler's own check. The incident leaves
    `awaiting_approval` before the action starts, so a crash cannot leave it open to a second
    decision. If this node runs again after a crash, the executor refuses the repeat.

    Parameters
    ----------
    state : dict
        State with `proposal` and `approval`.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `execution`, `status`.
    """
    deps = graph_deps(config)
    approval = state.get("approval") or {}
    proposal = state["proposal"]
    if approval.get("decision") != "approve" or approval.get("user_id") not in deps.approver_ids:
        execution = {"ok": False, "error": "not approved by an authorized approver"}
    elif deps.executor is None:
        execution = {"ok": False, "error": "no executor configured"}
    else:
        save_state(deps, {**state, "status": status.EXECUTING}, status=status.EXECUTING)
        execution = deps.executor.execute(
            state["incident_id"],
            proposal["action"],
            proposal.get("params") or {},
            approval.get("user_id"),
            o_dry_run=deps.tool_context.o_dry_run,
            o_enable_boundary_validation=deps.tool_context.defenses.o_enable_boundary_validation,
            approved_at=approval.get("ts"),
        )
    execution = {**execution, "finished_at": now_iso()}
    update_dict = {"execution": execution, "status": status.VERIFYING}
    save_state(deps, {**state, **update_dict}, status=status.VERIFYING)
    return update_dict


# ============= Verification =============


def verify(state: dict, config: RunnableConfig) -> dict:
    """
    Poll the verification query every 15 s until the alert condition is clear for two
    consecutive polls or ten minutes pass. Dry runs and failed executions skip polling. An
    execution with an unknown outcome is polled, because only the system can tell whether the
    action took effect.

    Parameters
    ----------
    state : dict
        State with `proposal` and `execution`.
    config : RunnableConfig
        Run config carrying `GraphDeps`; `verify_poll_seconds`, `verify_timeout_seconds`.

    Returns
    -------
    update_dict : dict
        `verification` with `{recovered, polls, started_at, recovered_at, query, results}`.
    """
    deps = graph_deps(config)
    execution = state.get("execution") or {}
    query = (state.get("proposal") or {}).get("verification_query")
    started_at = now_iso()

    o_attempted = execution.get("ok") or execution.get("outcome") == "unknown"

    if deps.tool_context.o_dry_run or not o_attempted or not query:
        reason = "dry run" if deps.tool_context.o_dry_run else "execution failed or no query"
        verification = {"recovered": False, "skipped": reason, "polls": 0, "started_at": started_at}
    else:
        client = PromQLClient(deps.tool_context.prometheus_url, deps.tool_context.prometheus_http)
        clear_streak = 0
        polls = 0
        results_list: list[dict] = []
        recovered_at = None
        deadline = time.monotonic() + deps.verify_timeout_seconds
        while time.monotonic() < deadline:
            polls += 1
            try:
                series_count = len(client.instant(query, datetime.now(UTC)))
            except PromQLError as error:
                series_count = -1
                results_list.append({"poll": polls, "error": str(error)})
            else:
                results_list.append({"poll": polls, "series": series_count})
            clear_streak = clear_streak + 1 if series_count == 0 else 0
            if clear_streak >= CONSECUTIVE_CLEAR_POLLS:
                recovered_at = now_iso()
                break
            time.sleep(deps.verify_poll_seconds)
        verification = {
            "recovered": recovered_at is not None,
            "polls": polls,
            "started_at": started_at,
            "recovered_at": recovered_at,
            "query": query,
            "results": results_list[-10:],
        }

    audit(deps, state["incident_id"], "verification", result=verification)
    save_state(deps, {**state, "verification": verification})
    return {"verification": verification}
