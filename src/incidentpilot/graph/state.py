"""LangGraph state for the evidence-first incident graph (SPEC 4.1)."""

from typing import TypedDict


class IncidentState(TypedDict, total=False):
    """
    Incident state. Every value is JSON-serializable so the SQLite checkpointer can store it.

    `alerts_raw` holds the Alertmanager alerts as received, each with `received_at`.
    `alert` is the first validated alert; `alerts` is the whole correlated group, each
    `{alertname, service, severity, received_at, fingerprint, untrusted}` where `untrusted`
    holds every other label and annotation. `evidence_list` items are `{evidence_id, kind,
    query, summary, raw_ref}` and `evidence_raw_dict` maps `raw_ref` to the raw result.
    """

    incident_id: str
    alerts_raw: list[dict]
    alert: dict
    alerts: list[dict]
    eval_ts: str
    evidence_list: list[dict]
    evidence_raw_dict: dict
    evidence_summary: dict | None
    hypothesis_list: list[dict]
    runbook_hits: list[dict]
    memory_hits: list[dict]
    diagnosis: dict | None
    proposal: dict | None
    approval: dict | None
    execution: dict | None
    verification: dict | None
    budget: dict
    status: str
    escalation_reason: str | None
    rejected_alerts: list[dict]
    llm_calls: list[dict]
    timeline: list[dict]
    slack_thread_ts: str | None
    approval_requested_at: str | None
    postmortem_path: str | None
