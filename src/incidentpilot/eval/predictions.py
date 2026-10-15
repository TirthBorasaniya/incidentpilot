"""Benchmark predictions from runs of the evidence-first graph."""

from datetime import datetime

from incidentpilot.common.models import cost_usd


def live_latency_seconds(recording_meta: dict) -> float | None:
    """
    Alert-to-diagnosis latency of the first agent incident, measured live.

    Parameters
    ----------
    recording_meta : dict
        `meta.json` of a recording.

    Returns
    -------
    latency : float | None
        Seconds from first alert arrival to diagnosis, None when not recorded.
    """
    incidents_list = (recording_meta.get("live_timing") or {}).get("agent_incidents") or []
    if not incidents_list:
        return None
    first = incidents_list[0]
    if not first.get("first_alert_at") or not first.get("diagnosed_at"):
        return None
    delta = datetime.fromisoformat(first["diagnosed_at"]) - datetime.fromisoformat(
        first["first_alert_at"]
    )
    return delta.total_seconds()


def graph_prediction(state: dict, llm_stats: dict, latency_seconds: float | None) -> dict:
    """
    Build a prediction from the final state of the evidence-first graph.

    Parameters
    ----------
    state : dict
        Final graph state.
    llm_stats : dict
        `UsageStats` fields of the run's client.
    latency_seconds : float | None
        Alert-to-diagnosis latency.

    Returns
    -------
    prediction : dict
        Keys consumed by `scoring.score_incident`.
    """
    diagnosis = state.get("diagnosis") or {}
    proposal = state.get("proposal") or {}
    llm_calls_list = state.get("llm_calls") or []
    return {
        "root_cause_category": diagnosis.get("root_cause_category"),
        "runbook_ranking": [hit["runbook_id"] for hit in state.get("runbook_hits") or []],
        "proposal": {"action": proposal.get("action"), "params": proposal.get("params") or {}}
        if proposal
        else None,
        "claims": diagnosis.get("claims") or [],
        "known_evidence_ids": [item["evidence_id"] for item in state.get("evidence_list") or []],
        "root_alert": diagnosis.get("root_alert"),
        "malformed_outputs": sum(1 for call in llm_calls_list if call["malformed_first"]),
        "structured_calls": len(llm_calls_list),
        "latency_seconds": latency_seconds,
        "prompt_tokens": int(llm_stats.get("prompt_tokens") or 0),
        "completion_tokens": int(llm_stats.get("completion_tokens") or 0),
        "cost_usd": cost_usd(llm_stats.get("per_model_tokens") or {}),
    }
