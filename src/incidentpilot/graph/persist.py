"""Writes from graph nodes to the incident record and audit log, skipped when the run is
not persisting."""

from typing import Any

from incidentpilot.common.audit import update_incident_fields, utc_now_iso, write_audit
from incidentpilot.graph.deps import GraphDeps

# ============= Constants =============

STATE_JSON_KEYS_LIST = [
    "eval_ts",
    "alerts",
    "rejected_alerts",
    "evidence_list",
    "evidence_raw_dict",
    "evidence_summary",
    "hypothesis_list",
    "runbook_hits",
    "memory_hits",
    "diagnosis",
    "proposal",
    "approval",
    "execution",
    "verification",
    "budget",
    "escalation_reason",
    "llm_calls",
    "slack_thread_ts",
    "approval_requested_at",
    "postmortem_path",
    "status",
]


def audit(deps: GraphDeps, incident_id: str, event: str, **fields_dict: Any) -> None:
    """One-line helper writing an audit row when persisting."""
    if deps.o_persist:
        write_audit(incident_id, event, db_path=deps.db_path, **fields_dict)


def save_state(deps: GraphDeps, state: dict, **columns_dict: Any) -> None:
    """
    Store the JSON-serializable state snapshot and any extra incident columns.

    Parameters
    ----------
    deps : GraphDeps
        Dependencies.
    state : dict
        State to snapshot; only `STATE_JSON_KEYS_LIST` is kept.
    **columns_dict : Any
        Additional incident columns, for example `status` or `diagnosed_at`.
    """
    if not deps.o_persist:
        return
    snapshot = {key: state.get(key) for key in STATE_JSON_KEYS_LIST}
    update_incident_fields(
        state["incident_id"], db_path=deps.db_path, state_json=snapshot, **columns_dict
    )


def now_iso() -> str:
    """One-line helper returning the current UTC time."""
    return utc_now_iso()
