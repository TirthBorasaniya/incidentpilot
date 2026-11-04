"""Node 12, report: final status, postmortem, Slack thread update, incident record closure,
and the incident memory entry."""

import logging

from langchain_core.runnables import RunnableConfig

from incidentpilot.common import status
from incidentpilot.graph.deps import graph_deps
from incidentpilot.graph.persist import audit, now_iso, save_state
from incidentpilot.graph.postmortem import write_postmortem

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


def memory_entry(state: dict, closing_status: str) -> dict:
    """One-line helper building the incident memory fields."""
    diagnosis = state.get("diagnosis") or {}
    return {
        "alerts": [alert["alertname"] for alert in state.get("alerts", [])],
        "evidence_summary": (state.get("evidence_summary") or {}).get("summary", ""),
        "diagnosis_summary": diagnosis.get("summary", ""),
        "root_cause_category": diagnosis.get("root_cause_category"),
        "action": (state.get("proposal") or {}).get("action"),
        "outcome": closing_status,
    }


def report(state: dict, config: RunnableConfig) -> dict:
    """
    Close the incident: status, Slack, record, memory.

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

    # written before the postmortem so its timeline ends with the closure
    audit(deps, state["incident_id"], "closed", result={"status": closing_status})
    final_state.update(postmortem_update(deps, final_state))

    if deps.notifier is not None:
        try:
            deps.notifier.post_report(final_state)
        # a Slack outage must not leave the incident open; the failure is logged
        except Exception as error:  # noqa: BLE001
            logger.warning(
                "slack report failed: %s", error, extra={"incident_id": state["incident_id"]}
            )

    if deps.memory_writer is not None and state.get("diagnosis"):
        try:
            deps.memory_writer(state["incident_id"], memory_entry(state, closing_status))
        # memory is an aid to later retrieval; failing to write it must not fail the incident
        except Exception as error:  # noqa: BLE001
            logger.warning("incident memory write failed: %s", error)

    save_state(deps, final_state, status=closing_status, closed_at=now_iso())
    update_dict = {"status": closing_status}
    if "postmortem_path" in final_state:
        update_dict["postmortem_path"] = final_state["postmortem_path"]
    return update_dict


def postmortem_update(deps, final_state: dict) -> dict:
    """
    Write the postmortem and report where it is.

    Parameters
    ----------
    deps : GraphDeps
        Dependencies; nothing is written unless `o_postmortem` is set and a directory given.
    final_state : dict
        Final state with the closing `status`.

    Returns
    -------
    update_dict : dict
        `postmortem_path` when a postmortem was written, otherwise empty. A failure is logged
        and audited; it never fails the incident.
    """
    if not deps.o_postmortem or deps.postmortem_dir is None:
        return {}
    try:
        result = write_postmortem(deps, final_state)
    # the postmortem is documentation; failing to write it must not fail the incident
    except Exception as error:  # noqa: BLE001
        logger.warning(
            "postmortem failed: %s", error, extra={"incident_id": final_state["incident_id"]}
        )
        audit(deps, final_state["incident_id"], "postmortem_failed", detail={"error": str(error)})
        return {}
    if result is None:
        return {}
    audit(
        deps,
        final_state["incident_id"],
        "postmortem_written",
        detail={"path": result["path"], **result["stats"]},
    )
    return {"postmortem_path": result["path"]}
