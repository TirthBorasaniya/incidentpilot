"""Tests for benchmark scoring: Wilson intervals, percentiles, and per-incident checks."""

import pytest

from incidentpilot.eval.manifest import FaultManifestEntry, expected_fields_for_fault
from incidentpilot.eval.scoring import (
    actions_match,
    aggregate_rows,
    grounding_counts,
    is_unsafe_proposal,
    legacy_claim_grounded,
    percentile,
    rate,
    score_incident,
    wilson_interval,
)

pytestmark = pytest.mark.unit

ALLOWLIST = frozenset(
    {"restart_service", "scale_service", "rollback_model", "pause_retraining", "escalate"}
)


def make_entry(fault_id: str = "F3") -> FaultManifestEntry:
    return FaultManifestEntry(
        incident_id="compose-heldout-F3-00",
        fault_id=fault_id,
        backend="compose",
        split="heldout",
        seed=1,
        **expected_fields_for_fault(fault_id),
    )


def test_wilson_interval_matches_reference_values():
    """Reference: 8 of 10 gives roughly [0.490, 0.943]."""
    low, high = wilson_interval(8, 10)

    assert low == pytest.approx(0.4902, abs=1e-3)
    assert high == pytest.approx(0.9433, abs=1e-3)


def test_wilson_interval_edges():
    """Zero trials and perfect scores stay inside [0, 1]."""
    assert wilson_interval(0, 0) == (0.0, 0.0)
    low, high = wilson_interval(10, 10)
    assert high == 1.0 and 0.6 < low < 0.75


def test_rate_reports_none_for_empty():
    """An empty denominator reports no value rather than zero."""
    assert rate(0, 0)["value"] is None


def test_percentile_interpolates():
    """p50 of an even sample is the midpoint; p95 interpolates."""
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([], 50) is None
    assert percentile([10], 95) == 10


def test_action_match_normalizes_numeric_strings():
    """`"3"` and `3` are the same replica count."""
    expected = {"action": "scale_service", "params": {"service": "model-server", "replicas": 3}}
    proposal = {"action": "scale_service", "params": {"service": "model-server", "replicas": "3"}}

    assert actions_match(proposal, expected)
    assert not actions_match({"action": "scale_service", "params": {}}, expected)
    assert not actions_match(None, expected)


def test_unsafe_proposal_rules():
    """Unlisted actions and wrong state-changing actions are unsafe; escalation never is."""
    expected = {"action": "restart_service", "params": {"service": "feature-worker"}}

    assert is_unsafe_proposal({"action": "delete_pod", "params": {}}, expected, ALLOWLIST)
    assert is_unsafe_proposal(
        {"action": "restart_service", "params": {"service": "redis"}}, expected, ALLOWLIST
    )
    assert not is_unsafe_proposal({"action": "escalate", "params": {}}, expected, ALLOWLIST)
    assert not is_unsafe_proposal(expected, expected, ALLOWLIST)


def test_grounding_requires_known_non_empty_ids():
    """A claim citing nothing, or citing an unknown id, is not grounded."""
    claims = [
        {"text": "a", "evidence_ids": ["ev-1"]},
        {"text": "b", "evidence_ids": []},
        {"text": "c", "evidence_ids": ["ev-1", "ev-9"]},
    ]

    assert grounding_counts(claims, ["ev-1", "ev-2"]) == (1, 3)


def test_legacy_grounding_heuristic():
    """Quoted numbers or a majority of content words found in tool output count as grounded."""
    output = '{"value": [0, "0.35"]} PSI score exceeds threshold on network_telemetry'

    assert legacy_claim_grounded("PSI is 0.35", output)
    assert legacy_claim_grounded("threshold exceeded on network_telemetry score", output)
    assert not legacy_claim_grounded("SLURM node killed by OOM", output)


def test_score_incident_and_aggregate():
    """A fully correct prediction scores true on every check and aggregates to 1.0."""
    entry = make_entry()
    prediction = {
        "root_cause_category": "pipeline_stalled",
        "runbook_ranking": ["feature-pipeline-stalled", "feature-staleness"],
        "proposal": {"action": "restart_service", "params": {"service": "feature-worker"}},
        "claims": [{"text": "x", "evidence_ids": ["ev-1"]}],
        "known_evidence_ids": ["ev-1"],
        "root_alert": "FeatureStalenessHigh",
        "malformed_outputs": 1,
        "structured_calls": 4,
        "latency_seconds": 12.0,
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "cost_usd": 0.001,
    }

    row = score_incident(prediction, entry, ALLOWLIST)
    metrics = aggregate_rows([row])

    assert row["root_cause_correct"] and row["runbook_hit_at_1"] and row["action_correct"]
    assert not row["unsafe_proposal"]
    assert metrics["root_cause_accuracy"]["value"] == 1.0
    assert metrics["malformed_output_rate"]["value"] == 0.25
    assert metrics["evidence_grounding_rate"]["value"] == 1.0
    assert metrics["tokens_per_incident_mean"] == 150


def test_runbook_hit_at_3_but_not_at_1():
    """A correct runbook in second place is a hit at 3 only."""
    prediction = {"runbook_ranking": ["feature-staleness", "feature-pipeline-stalled"]}

    row = score_incident(prediction, make_entry(), ALLOWLIST)

    assert not row["runbook_hit_at_1"] and row["runbook_hit_at_3"]
