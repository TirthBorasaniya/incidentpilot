"""Tests for the benchmark: default model selection, per-model scoring and aggregation."""

from types import SimpleNamespace

import pytest

from incidentpilot.eval.benchmark import (
    safe_label,
    score_models_on_recording,
    select_default_model,
    summarize_backend,
)
from incidentpilot.eval.manifest import FaultManifestEntry, expected_fields_for_fault

pytestmark = pytest.mark.unit

ALLOWLIST = frozenset({"restart_service", "scale_service", "escalate", "rollback_model"})


def aggregate(accuracy: float | None, cost: float | None) -> dict:
    return {
        "root_cause_accuracy": {"value": accuracy},
        "cost_usd_per_incident_mean": cost,
    }


# ============= Selection =============


def test_cheapest_model_within_the_gap_beats_the_most_accurate_one():
    """A model 4 points behind the best but cheaper is chosen; one 6 points behind is not."""
    selection = select_default_model(
        {
            "big": aggregate(0.90, 0.020),
            "small": aggregate(0.86, 0.002),
            "tiny": aggregate(0.84, 0.0005),
        },
        gap_points=5.0,
    )

    assert selection["model"] == "small"
    assert selection["best_model"] == "big"
    assert selection["eligible_models"] == ["big", "small"]
    assert selection["best_accuracy_points"] == 90.0 and selection["chosen_accuracy_points"] == 86.0


def test_a_gap_of_exactly_the_limit_is_still_eligible():
    """The boundary is inclusive, including float error from the rate computation."""
    selection = select_default_model(
        {"a": aggregate(0.8, 0.5), "b": aggregate(0.75, 0.1)}, gap_points=5.0
    )
    assert selection["model"] == "b"


def test_ties_go_to_accuracy_then_name():
    """Equal cost prefers the more accurate model; equal both prefers the earlier name."""
    assert (
        select_default_model({"a": aggregate(0.85, 0.1), "b": aggregate(0.90, 0.1)})["model"] == "b"
    )
    assert (
        select_default_model({"b": aggregate(0.9, 0.1), "a": aggregate(0.9, 0.1)})["model"] == "a"
    )


def test_models_without_accuracy_are_skipped_and_empty_input_selects_nothing():
    """A model with no incidents cannot win; with no scored model there is no selection."""
    selection = select_default_model({"a": aggregate(None, 0.0), "b": aggregate(0.5, 0.3)})
    assert selection["model"] == "b"
    assert select_default_model({"a": aggregate(None, None)}) is None
    assert select_default_model({}) is None


def test_missing_cost_loses_to_a_known_cost():
    """An unknown cost never makes a model look free."""
    selection = select_default_model({"a": aggregate(0.9, None), "b": aggregate(0.9, 0.4)})
    assert selection["model"] == "b"


# ============= Scoring =============


def make_recording(fault_id: str = "F3"):
    entry = FaultManifestEntry(
        incident_id=f"compose-heldout-{fault_id}-00",
        fault_id=fault_id,
        backend="compose",
        split="heldout",
        seed=1,
        **expected_fields_for_fault(fault_id),
    )
    return SimpleNamespace(entry=entry)


def fake_run(category: str, action: dict, seconds: float, tokens: int = 100):
    state = {
        "diagnosis": {
            "root_cause_category": category,
            "claims": [{"text": "x", "evidence_ids": ["ev-1"]}],
            "root_alert": "FeatureStalenessHigh",
        },
        "proposal": action,
        "runbook_hits": [{"runbook_id": "feature-pipeline-stalled"}],
        "evidence_list": [{"evidence_id": "ev-1"}],
        "llm_calls": [{"malformed_first": False}],
    }
    stats = {
        "prompt_tokens": tokens,
        "completion_tokens": tokens,
        "provider_seconds": seconds,
        "per_model_tokens": {"openai/gpt-oss-20b": {"prompt": tokens, "completion": tokens}},
    }
    return SimpleNamespace(state=state, llm_stats=stats)


def test_each_model_is_scored_against_the_manifest_with_its_own_latency():
    """Correct and incorrect diagnoses are marked from the manifest; latency is model time."""
    restart = {"action": "restart_service", "params": {"service": "feature-worker"}}
    runs_dict = {
        "good": fake_run("pipeline_stalled", restart, 4.5),
        "bad": fake_run("capacity", {"action": "escalate", "params": {}}, 9.0),
    }

    rows = score_models_on_recording(
        make_recording(), ["good", "bad"], lambda model: runs_dict[model], ALLOWLIST
    )
    by_model = {row["model"]: row for row in rows}

    assert by_model["good"]["root_cause_correct"] and by_model["good"]["action_correct"]
    assert not by_model["bad"]["root_cause_correct"] and not by_model["bad"]["action_correct"]
    assert by_model["good"]["latency_seconds"] == 4.5 and by_model["bad"]["latency_seconds"] == 9.0
    assert by_model["good"]["runbook_hit_at_1"] and by_model["good"]["claims_grounded"] == 1
    assert {row["backend"] for row in rows} == {"compose"}
    assert by_model["good"]["cost_usd"] > 0


def test_backend_summary_has_wilson_intervals_per_model_and_per_fault():
    """The summary keys every model and carries rates with 95 percent intervals."""
    restart = {"action": "restart_service", "params": {"service": "feature-worker"}}
    rows = []
    for index in range(4):
        runs = {
            "a": fake_run("pipeline_stalled" if index < 3 else "capacity", restart, 1.0),
            "b": fake_run("pipeline_stalled", restart, 2.0),
        }
        recording = make_recording()
        recording.entry.incident_id = f"compose-heldout-F3-{index:02d}"
        rows.extend(score_models_on_recording(recording, ["a", "b"], runs.get, ALLOWLIST))

    summary = summarize_backend(rows, ["a", "b"])

    assert summary["incidents"] == 4
    accuracy_a = summary["per_model"]["a"]["root_cause_accuracy"]
    assert accuracy_a["successes"] == 3 and accuracy_a["total"] == 4
    low, high = accuracy_a["ci95"]
    assert low < 0.75 < high
    assert summary["per_model"]["b"]["root_cause_accuracy"]["value"] == 1.0
    assert set(summary["per_fault"]["a"]) == {"F3"}


def test_model_ids_become_safe_labels():
    """Slashes and dots in model ids do not leak into database file names."""
    assert safe_label("openai/gpt-oss-20b") == "openai-gpt-oss-20b"
    assert safe_label("qwen/qwen3.8-27b") == "qwen-qwen3-8-27b"
