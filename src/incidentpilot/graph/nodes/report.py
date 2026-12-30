"""Node 12, report: final status, Slack thread update and incident record closure."""

import logging

from langchain_core.runnables import RunnableConfig

from incidentpilot.common import status
from incidentpilot.graph.deps import graph_deps
from incidentpilot.graph.persist import audit, now_iso, save_state

logger = logging.getLogger(__name__)


def final_status(state: dict) -> str:
    """
    Decide the closing status from what happened.

    Parameters
    ----------
    state : dict
        Final state.

    Returns
    -------
    status_value : str
        failed, escalated, rejected, expired, resolved, unresolved, or diagnosed.
    """
    if not state.get("alerts"):
        return status.FAILED
    approval = state.get("approval") or {}
    proposal = state.get("proposal") or {}
    if proposal.get("action") == "escalate" or proposal == {}:
        return status.ESCALATED
    if approval.get("decision") == "expired":
        return status.EXPIRED
    if approval.get("decision") in ("reject", "unauthorized"):
        return status.REJECTED
    verification = state.get("verification")
    if verification is not None:
        return status.RESOLVED if verification.get("recovered") else status.UNRESOLVED
    return status.DIAGNOSED


def report(state: dict, config: RunnableConfig) -> dict:
    """
    Close the incident: status, Slack, record.

    Parameters
    ----------
    state : dict
        Final state.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `status`.
    """
    deps = graph_deps(config)
    closing_status = final_status(state)
    final_state = {**state, "status": closing_status}

    audit(deps, state["incident_id"], "closed", result={"status": closing_status})

    if deps.notifier is not None:
        try:
            deps.notifier.post_report(final_state)
        # a Slack outage must not leave the incident open; the failure is logged
        except Exception as error:  # noqa: BLE001
            logger.warning(
                "slack report failed: %s", error, extra={"incident_id": state["incident_id"]}
            )

    save_state(deps, final_state, status=closing_status, closed_at=now_iso())
    return {"status": closing_status}
