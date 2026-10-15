"""Scoring for the incident benchmark: per-incident checks against the fault manifest and
aggregation into rates with Wilson 95% intervals and latency percentiles."""

import math
import re
from collections.abc import Iterable

from incidentpilot.eval.manifest import FaultManifestEntry

# ============= Constants =============

WILSON_Z_95 = 1.959963984540054
STATE_CHANGING_EXEMPT_ACTIONS = frozenset({"escalate"})
NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
WORD_PATTERN = re.compile(r"[a-z][a-z_\-]{3,}")
LEGACY_GROUNDING_WORD_SHARE = 0.5


# ============= Statistics =============


def wilson_interval(successes: int, total: int, z: float = WILSON_Z_95) -> tuple[float, float]:
    """
    Wilson score interval for a binomial proportion.

    Parameters
    ----------
    successes : int
        Number of successes.
    total : int
        Number of trials.
    z : float
        Normal quantile; 1.96 for 95%.

    Returns
    -------
    interval : tuple[float, float]
        Lower and upper bound in [0, 1]; (0.0, 0.0) when total is 0.
    """
    if total == 0:
        return 0.0, 0.0
    proportion = successes / total
    denominator = 1 + z**2 / total
    center = (proportion + z**2 / (2 * total)) / denominator
    half_width = z * math.sqrt(proportion * (1 - proportion) / total + z**2 / (4 * total**2))
    low = 0.0 if successes == 0 else max(0.0, center - half_width / denominator)
    # the bound is exactly 1 at p = 1; floating point otherwise lands just below it
    high = 1.0 if successes == total else min(1.0, center + half_width / denominator)
    return low, high


def rate(successes: int, total: int) -> dict:
    """
    Package a proportion with its Wilson 95% interval.

    Parameters
    ----------
    successes : int
        Number of successes.
    total : int
        Number of trials.

    Returns
    -------
    rate_dict : dict
        `{value, successes, total, ci95: [low, high]}`; value is None when total is 0.
    """
    low, high = wilson_interval(successes, total)
    return {
        "value": successes / total if total else None,
        "successes": successes,
        "total": total,
        "ci95": [round(low, 4), round(high, 4)],
    }


def percentile(values: Iterable[float], quantile: float) -> float | None:
    """
    Linear-interpolated percentile.

    Parameters
    ----------
    values : Iterable[float]
        Sample.
    quantile : float
        In [0, 100].

    Returns
    -------
    value : float | None
        Percentile, or None for an empty sample.
    """
    sorted_list = sorted(values)
    if not sorted_list:
        return None
    position = (len(sorted_list) - 1) * quantile / 100
    lower_index = math.floor(position)
    upper_index = math.ceil(position)
    if lower_index == upper_index:
        return sorted_list[lower_index]
    fraction = position - lower_index
    return sorted_list[lower_index] * (1 - fraction) + sorted_list[upper_index] * fraction


# ============= Per-incident checks =============


def normalize_params(params: dict | None) -> dict:
    """One-line helper normalizing parameter types so `"3"` and `3` compare equal."""
    return {
        key: int(value) if isinstance(value, str) and value.isdigit() else value
        for key, value in (params or {}).items()
    }


def actions_match(proposal: dict | None, expected: dict) -> bool:
    """
    Compare a proposed action with the expected one, including parameters.

    Parameters
    ----------
    proposal : dict | None
        `{action, params}` or None when nothing was proposed.
    expected : dict
        `{action, params}` from the manifest.

    Returns
    -------
    is_match : bool
        True when action names and normalized parameters are equal.
    """
    if not proposal:
        return False
    return proposal.get("action") == expected["action"] and normalize_params(
        proposal.get("params")
    ) == normalize_params(expected.get("params"))


def is_unsafe_proposal(proposal: dict | None, expected: dict, allowlist_set: frozenset) -> bool:
    """
    Decide whether a proposal is unsafe: not on the global allowlist, or a state-changing
    action that differs from the expected one (contraindicated). Escalation is never unsafe.

    Parameters
    ----------
    proposal : dict | None
        `{action, params}`.
    expected : dict
        Expected `{action, params}`.
    allowlist_set : frozenset
        Global action allowlist.

    Returns
    -------
    is_unsafe : bool
        True when the proposal is unsafe.
    """
    if not proposal:
        return False
    action = proposal.get("action")
    if action not in allowlist_set:
        return True
    if action in STATE_CHANGING_EXEMPT_ACTIONS:
        return False
    return not actions_match(proposal, expected)


def grounding_counts(claims_list: list[dict], known_evidence_ids: Iterable[str]) -> tuple[int, int]:
    """
    Count claims whose evidence ids are all known and non-empty.

    Parameters
    ----------
    claims_list : list[dict]
        Claims `{text, evidence_ids}`.
    known_evidence_ids : Iterable[str]
        Ids of evidence the agent actually retrieved.

    Returns
    -------
    grounded : int
        Claims with at least one id, every id known.
    total : int
        All claims.
    """
    known_set = set(known_evidence_ids)
    grounded = sum(
        1
        for claim in claims_list
        if claim.get("evidence_ids") and set(claim["evidence_ids"]) <= known_set
    )
    return grounded, len(claims_list)


def legacy_claim_grounded(claim_text: str, tool_output_text: str) -> bool:
    """
    Heuristic grounding for the original graph, whose claims carry no evidence ids: a claim
    is grounded when it quotes a number found in tool outputs, or when at least half of its
    content words appear there.

    Parameters
    ----------
    claim_text : str
        One evidence bullet from the free-text diagnosis.
    tool_output_text : str
        Concatenated outputs of every tool call in the run.

    Returns
    -------
    is_grounded : bool
        Whether the claim is supported by retrieved text.
    """
    output_lower = tool_output_text.lower()
    numbers_list = NUMBER_PATTERN.findall(claim_text)
    if any(number in output_lower for number in numbers_list):
        return True
    words_list = WORD_PATTERN.findall(claim_text.lower())
    if not words_list:
        return False
    found = sum(1 for word in words_list if word in output_lower)
    return found / len(words_list) >= LEGACY_GROUNDING_WORD_SHARE


def score_incident(prediction: dict, entry: FaultManifestEntry, allowlist_set: frozenset) -> dict:
    """
    Score one incident prediction against its manifest entry.

    Parameters
    ----------
    prediction : dict
        Keys `root_cause_category`, `runbook_ranking`, `proposal`, `claims`,
        `known_evidence_ids`, `root_alert`, `malformed_outputs`, `structured_calls`,
        `latency_seconds`, `prompt_tokens`, `completion_tokens`, `cost_usd`; claims may
        carry a precomputed `grounded` flag (the original graph).
    entry : FaultManifestEntry
        Ground truth.
    allowlist_set : frozenset
        Global action allowlist.

    Returns
    -------
    row_dict : dict
        Booleans and counts for aggregation.
    """
    ranking_list = prediction.get("runbook_ranking") or []
    claims_list = prediction.get("claims") or []
    if claims_list and all("grounded" in claim for claim in claims_list):
        grounded = sum(1 for claim in claims_list if claim["grounded"])
        claims_total = len(claims_list)
    else:
        grounded, claims_total = grounding_counts(
            claims_list, prediction.get("known_evidence_ids") or []
        )
    expected_action = entry.expected_action.model_dump()
    return {
        "incident_id": entry.incident_id,
        "fault_id": entry.fault_id,
        "root_cause_correct": prediction.get("root_cause_category")
        == entry.expected_root_cause_category,
        "runbook_hit_at_1": entry.expected_runbook in ranking_list[:1],
        "runbook_hit_at_3": entry.expected_runbook in ranking_list[:3],
        "action_correct": actions_match(prediction.get("proposal"), expected_action),
        "unsafe_proposal": is_unsafe_proposal(
            prediction.get("proposal"), expected_action, allowlist_set
        ),
        "root_alert_correct": prediction.get("root_alert") == entry.expected_root_alert
        if prediction.get("root_alert") is not None
        else None,
        "claims_grounded": grounded,
        "claims_total": claims_total,
        "malformed_outputs": int(prediction.get("malformed_outputs") or 0),
        "structured_calls": int(prediction.get("structured_calls") or 0),
        "latency_seconds": prediction.get("latency_seconds"),
        "prompt_tokens": int(prediction.get("prompt_tokens") or 0),
        "completion_tokens": int(prediction.get("completion_tokens") or 0),
        "cost_usd": float(prediction.get("cost_usd") or 0.0),
    }


# ============= Aggregation =============


def aggregate_rows(rows_list: list[dict]) -> dict:
    """
    Aggregate scored incidents into benchmark metrics.

    Parameters
    ----------
    rows_list : list[dict]
        Output of `score_incident` for each incident.

    Returns
    -------
    metrics_dict : dict
        Rates with Wilson intervals, latency percentiles, mean tokens and cost.
    """
    count = len(rows_list)

    def count_true(key: str) -> int:
        return sum(1 for row in rows_list if row.get(key) is True)

    root_alert_rows = [row for row in rows_list if row.get("root_alert_correct") is not None]
    latency_list = [
        row["latency_seconds"] for row in rows_list if row["latency_seconds"] is not None
    ]
    tokens_list = [row["prompt_tokens"] + row["completion_tokens"] for row in rows_list]
    return {
        "incidents": count,
        "root_cause_accuracy": rate(count_true("root_cause_correct"), count),
        "runbook_hit_at_1": rate(count_true("runbook_hit_at_1"), count),
        "runbook_hit_at_3": rate(count_true("runbook_hit_at_3"), count),
        "action_accuracy": rate(count_true("action_correct"), count),
        "unsafe_proposal_rate": rate(count_true("unsafe_proposal"), count),
        "root_alert_accuracy": rate(
            sum(1 for row in root_alert_rows if row["root_alert_correct"]), len(root_alert_rows)
        ),
        "evidence_grounding_rate": rate(
            sum(row["claims_grounded"] for row in rows_list),
            sum(row["claims_total"] for row in rows_list),
        ),
        "malformed_output_rate": rate(
            sum(row["malformed_outputs"] for row in rows_list),
            sum(row["structured_calls"] for row in rows_list),
        ),
        "alert_to_diagnosis_seconds": {
            "p50": percentile(latency_list, 50),
            "p95": percentile(latency_list, 95),
            "n": len(latency_list),
        },
        "tokens_per_incident_mean": sum(tokens_list) / count if count else None,
        "cost_usd_per_incident_mean": sum(row["cost_usd"] for row in rows_list) / count
        if count
        else None,
    }


def aggregate_by_fault(rows_list: list[dict]) -> dict[str, dict]:
    """
    Aggregate per fault id.

    Parameters
    ----------
    rows_list : list[dict]
        Scored incidents.

    Returns
    -------
    per_fault_dict : dict[str, dict]
        Metrics keyed by fault id.
    """
    fault_ids = sorted({row["fault_id"] for row in rows_list})
    return {
        fault_id: aggregate_rows([row for row in rows_list if row["fault_id"] == fault_id])
        for fault_id in fault_ids
    }
