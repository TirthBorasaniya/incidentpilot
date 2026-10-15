"""Node 1, ingest: validate each alert of the group, keep trusted fields separate from
untrusted labels and annotations, reject unknown alerts and services, and pin the
evaluation time."""

from datetime import datetime, timedelta

from langchain_core.runnables import RunnableConfig

from incidentpilot.api.models import AlertModel
from incidentpilot.common import status
from incidentpilot.graph.budget import new_budget
from incidentpilot.graph.deps import graph_deps
from incidentpilot.graph.persist import audit, save_state
from incidentpilot.tools.templates import known_alert_names, templates_config
from incidentpilot.tools.validation import ALLOWLISTS_DICT

# ============= Constants =============

TRUSTED_LABELS = frozenset({"alertname", "service", "severity"})


def split_alert(raw_alert: dict) -> dict:
    """
    Separate an Alertmanager alert into trusted and untrusted fields.

    Parameters
    ----------
    raw_alert : dict
        `AlertModel` fields plus `received_at`.

    Returns
    -------
    alert_dict : dict
        `{alertname, service, severity, fingerprint, starts_at, received_at, untrusted}`;
        `untrusted` holds every other label and all annotations.
    """
    alert = AlertModel.model_validate(raw_alert)
    labels_dict = dict(alert.labels)
    return {
        "alertname": labels_dict.get("alertname", ""),
        "service": labels_dict.get("service", ""),
        "severity": labels_dict.get("severity", ""),
        "fingerprint": alert.fingerprint,
        "starts_at": alert.startsAt.isoformat(),
        "received_at": raw_alert["received_at"],
        "untrusted": {
            "labels": {k: v for k, v in labels_dict.items() if k not in TRUSTED_LABELS},
            "annotations": dict(alert.annotations),
        },
    }


def rejection_reason(alert_dict: dict, profile: str, o_enable_allowlist: bool) -> str | None:
    """
    Explain why an alert is rejected, or return None when it is accepted.

    Parameters
    ----------
    alert_dict : dict
        Output of `split_alert`.
    profile : str
        Deployment profile.
    o_enable_allowlist : bool
        Service allowlist toggle; unknown alert names are always rejected.

    Returns
    -------
    reason : str | None
        Rejection reason.
    """
    if alert_dict["alertname"] not in known_alert_names():
        return f"unknown alert {alert_dict['alertname']!r}"
    allowed_set = set(ALLOWLISTS_DICT["alert_services"].get(profile, []))
    if o_enable_allowlist and alert_dict["service"] not in allowed_set:
        return f"unknown service {alert_dict['service']!r}"
    return None


def ingest(state: dict, config: RunnableConfig) -> dict:
    """
    Validate the alert group and initialize the incident state.

    Parameters
    ----------
    state : dict
        Must contain `incident_id` and `alerts_raw`; replay may preset `eval_ts`.
    config : RunnableConfig
        Run config carrying `GraphDeps`.

    Returns
    -------
    update_dict : dict
        `alert`, `alerts`, `rejected_alerts`, `eval_ts`, `budget`, `status`, initial lists.
    """
    deps = graph_deps(config)
    context = deps.tool_context
    accepted_list: list[dict] = []
    rejected_list: list[dict] = []
    for raw_alert in state["alerts_raw"]:
        alert_dict = split_alert(raw_alert)
        reason = rejection_reason(alert_dict, context.profile, context.defenses.o_enable_allowlist)
        if reason is None:
            accepted_list.append(alert_dict)
        else:
            rejected_list.append({"alertname": alert_dict["alertname"], "reason": reason})

    eval_ts = state.get("eval_ts")
    if eval_ts is None and accepted_list:
        settle = timedelta(seconds=templates_config()["evidence"]["settle_seconds"])
        first_received = min(
            datetime.fromisoformat(alert["received_at"]) for alert in accepted_list
        )
        eval_ts = (first_received - settle).isoformat()
    if eval_ts is not None:
        context.eval_ts = datetime.fromisoformat(eval_ts)

    update_dict = {
        "alert": accepted_list[0] if accepted_list else {},
        "alerts": accepted_list,
        "rejected_alerts": rejected_list,
        "eval_ts": eval_ts,
        "evidence_list": [],
        "evidence_raw_dict": {},
        "hypothesis_list": [],
        "runbook_hits": [],
        "memory_hits": [],
        "llm_calls": [],
        "budget": new_budget(),
        "status": status.INVESTIGATING if accepted_list else status.FAILED,
        "escalation_reason": None if accepted_list else "no valid alerts in the group",
    }
    for alert_dict in accepted_list:
        audit(
            deps,
            state["incident_id"],
            "alert_received",
            detail={
                "alertname": alert_dict["alertname"],
                "service": alert_dict["service"],
                "received_at": alert_dict["received_at"],
            },
        )
    for rejected_dict in rejected_list:
        audit(deps, state["incident_id"], "alert_rejected", detail=rejected_dict)
    save_state(deps, {**state, **update_dict}, status=update_dict["status"])
    return update_dict
