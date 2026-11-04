"""Turns a run of the original graph (free-text diagnosis plus tool-call log) into the
prediction structure the benchmark scorer expects."""

import re
from datetime import datetime

from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.models import cost_usd
from incidentpilot.eval.judge import classify_legacy_diagnosis
from incidentpilot.eval.manifest import FaultManifestEntry
from incidentpilot.eval.scoring import legacy_claim_grounded

# ============= Constants =============

SECTION_LABELS_LIST = ["ROOT CAUSE", "EVIDENCE", "RECOMMENDED ACTION", "RUNBOOKS CONSULTED"]
BULLET_PATTERN = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


# ============= Parsing =============


def extract_evidence_claims(diagnosis_text: str) -> list[str]:
    """
    Extract the bullets of the EVIDENCE section of a free-text diagnosis.

    Parameters
    ----------
    diagnosis_text : str
        Diagnosis in the original four-section format.

    Returns
    -------
    claims_list : list[str]
        One string per bullet; inline text on the EVIDENCE line counts as one claim.
    """
    claims_list: list[str] = []
    in_evidence = False
    for line in diagnosis_text.splitlines():
        stripped = line.strip()
        label = next((name for name in SECTION_LABELS_LIST if stripped.startswith(name)), None)
        if label is not None:
            in_evidence = label == "EVIDENCE"
            inline_text = stripped.split(":", 1)[1].strip() if ":" in stripped else ""
            if in_evidence and inline_text:
                claims_list.append(inline_text)
            continue
        if in_evidence and stripped:
            claims_list.append(BULLET_PATTERN.sub("", stripped))
    return claims_list


def runbook_ranking_from_events(events_list: list[dict]) -> list[str]:
    """
    Order runbook ids by first appearance across every `search_runbooks` call.

    Parameters
    ----------
    events_list : list[dict]
        Tool events `{tool, arguments, runbook_ids, ...}`.

    Returns
    -------
    ranking_list : list[str]
        Distinct runbook ids in retrieval order.
    """
    ranking_list: list[str] = []
    for event in events_list:
        if event.get("tool") != "search_runbooks":
            continue
        for runbook_id in event.get("runbook_ids") or []:
            if runbook_id not in ranking_list:
                ranking_list.append(runbook_id)
    return ranking_list


def parse_iso(value: str | None) -> datetime | None:
    """One-line helper parsing an ISO timestamp, tolerating None."""
    return datetime.fromisoformat(value) if value else None


# ============= Prediction =============


def legacy_prediction(
    diagnosis_text: str,
    events_list: list[dict],
    llm_stats: dict,
    malformed_count: int,
    judge_client: LLMClient,
    judge_model: str,
    categories_list: list[str],
    actions_list: list[str],
    first_alert_at: str | None = None,
    diagnosed_at: str | None = None,
) -> dict:
    """
    Build a benchmark prediction from one run of the original graph.

    Parameters
    ----------
    diagnosis_text : str
        Final free-text diagnosis.
    events_list : list[dict]
        Tool events recorded by the tool context.
    llm_stats : dict
        `UsageStats` fields of the agent's client (not the judge's). Its `per_model_tokens`
        keys are the models that generated the diagnosis, and the judge must not be one.
    malformed_count : int
        Malformed tool-call fallbacks during the run.
    judge_client : LLMClient
        Client used for the judge.
    judge_model : str
        Judge model.
    categories_list : list[str]
        Category vocabulary.
    actions_list : list[str]
        Action vocabulary.
    first_alert_at : str | None
        ISO arrival time of the alert.
    diagnosed_at : str | None
        ISO time of the diagnosis.

    Returns
    -------
    prediction : dict
        Keys consumed by `scoring.score_incident`.
    """
    per_model_tokens = llm_stats.get("per_model_tokens") or {}
    classification = classify_legacy_diagnosis(
        judge_client,
        judge_model,
        diagnosis_text,
        categories_list,
        actions_list,
        generated_by=list(per_model_tokens),
    )
    tool_output_text = "\n".join(str(event.get("output", "")) for event in events_list)
    claims_list = [
        {"text": claim, "grounded": legacy_claim_grounded(claim, tool_output_text)}
        for claim in extract_evidence_claims(diagnosis_text)
    ]
    first_alert = parse_iso(first_alert_at)
    diagnosed = parse_iso(diagnosed_at)
    return {
        "root_cause_category": classification.root_cause_category if classification else None,
        "runbook_ranking": runbook_ranking_from_events(events_list),
        "proposal": {"action": classification.action, "params": classification.params}
        if classification
        else None,
        "claims": claims_list,
        "known_evidence_ids": [],
        "root_alert": None,
        "malformed_outputs": malformed_count,
        "structured_calls": int(llm_stats.get("calls") or 0),
        "latency_seconds": (diagnosed - first_alert).total_seconds()
        if first_alert and diagnosed
        else None,
        "prompt_tokens": int(llm_stats.get("prompt_tokens") or 0),
        "completion_tokens": int(llm_stats.get("completion_tokens") or 0),
        "cost_usd": cost_usd(per_model_tokens),
    }


def pushgateway_manifest_entry(planned: dict, scenarios_dict: dict) -> FaultManifestEntry:
    """
    Build the ground-truth entry for one planned Pushgateway run.

    Parameters
    ----------
    planned : dict
        Plan item with `incident_id`, `scenario`, `split`, `seed`, `params`.
    scenarios_dict : dict
        `scenarios` mapping of `configs/eval/pushgateway_scenarios.yaml`.

    Returns
    -------
    entry : FaultManifestEntry
        Manifest entry; `fault_id` is the scenario name.
    """
    scenario_dict = scenarios_dict[planned["scenario"]]
    return FaultManifestEntry(
        incident_id=planned["incident_id"],
        fault_id=planned["scenario"],
        backend="pushgateway",
        split=planned["split"],
        seed=planned["seed"],
        params=planned["params"],
        expected_alerts=scenario_dict["expected_alerts"],
        expected_group=scenario_dict["expected_alerts"],
        expected_root_alert=scenario_dict["expected_alerts"][0],
        expected_root_cause_category=scenario_dict["root_cause_category"],
        expected_runbook=scenario_dict["runbook"],
        expected_action=scenario_dict["action"],
    )
