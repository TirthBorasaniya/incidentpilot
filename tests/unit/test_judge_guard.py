"""Tests that the judge model is never asked to grade output it generated itself."""

import pytest

from incidentpilot.common.config import load_config
from incidentpilot.common.models import models_config
from incidentpilot.eval.judge import (
    JudgeIndependenceError,
    LegacyClassification,
    RootCauseRating,
    assert_independent_judge,
    classify_legacy_diagnosis,
    rate_root_cause,
    select_independent_judge,
)
from incidentpilot.eval.legacy_scoring import legacy_prediction

pytestmark = pytest.mark.unit

JUDGE = "qwen/qwen3.8-27b"
AGENT = "openai/gpt-oss-20b"
CATEGORIES = ["capacity", "bad_deploy"]
ACTIONS = ["escalate", "rollback_model"]
DIAGNOSIS = "ROOT CAUSE: bad deploy\nRECOMMENDED ACTION: roll back the model"


class RecordingClient:
    """Stands in for the LLM client and records every judge call."""

    def __init__(self, parsed):
        self.parsed = parsed
        self.calls = []

    def structured(self, model, messages, schema, **kwargs):
        self.calls.append(model)
        return self.parsed, {}


def classification_client():
    return RecordingClient(
        LegacyClassification(root_cause_category="bad_deploy", action="escalate")
    )


def test_guard_rejects_the_judge_as_a_generator_ignoring_case_and_whitespace():
    """Any overlap between judge and generating models raises, however it is spelled."""
    with pytest.raises(JudgeIndependenceError, match="generated the output"):
        assert_independent_judge(JUDGE, [AGENT, JUDGE])
    with pytest.raises(JudgeIndependenceError):
        assert_independent_judge(JUDGE, [f"  {JUDGE.upper()} "])


def test_guard_accepts_a_different_model_and_rejects_unknown_provenance():
    """A distinct generator passes; an empty provenance cannot be shown independent."""
    assert_independent_judge(JUDGE, [AGENT])
    with pytest.raises(JudgeIndependenceError, match="unknown"):
        assert_independent_judge(JUDGE, [])


def test_classification_refuses_before_calling_the_judge():
    """A same-model classification fails closed without spending a judge call."""
    client = classification_client()
    with pytest.raises(JudgeIndependenceError):
        classify_legacy_diagnosis(client, JUDGE, DIAGNOSIS, CATEGORIES, ACTIONS, [JUDGE])
    assert client.calls == []
    result = classify_legacy_diagnosis(client, JUDGE, DIAGNOSIS, CATEGORIES, ACTIONS, [AGENT])
    assert result is not None and client.calls == [JUDGE]


def test_root_cause_rating_refuses_before_calling_the_judge():
    """Postmortem rating applies the same guard."""
    client = RecordingClient(RootCauseRating(rating="correct", reason="matches"))
    with pytest.raises(JudgeIndependenceError):
        rate_root_cause(client, JUDGE, "bad deploy", "fault F2", [JUDGE])
    assert client.calls == []
    assert rate_root_cause(client, JUDGE, "bad deploy", "fault F2", [AGENT]) is not None


def test_legacy_prediction_uses_the_models_that_actually_generated_the_text():
    """The agent's recorded models are the provenance; the judge among them is refused."""
    stats = {"per_model_tokens": {AGENT: {"prompt": 1, "completion": 1}}, "calls": 1}
    client = classification_client()
    prediction = legacy_prediction(DIAGNOSIS, [], stats, 0, client, JUDGE, CATEGORIES, ACTIONS)
    assert prediction["root_cause_category"] == "bad_deploy"

    tainted = {"per_model_tokens": {AGENT: {"prompt": 1, "completion": 1}, JUDGE: {}}}
    client = classification_client()
    with pytest.raises(JudgeIndependenceError):
        legacy_prediction(DIAGNOSIS, [], tainted, 0, client, JUDGE, CATEGORIES, ACTIONS)
    assert client.calls == []
    with pytest.raises(JudgeIndependenceError, match="unknown"):
        legacy_prediction(DIAGNOSIS, [], {}, 0, client, JUDGE, CATEGORIES, ACTIONS)


def test_configured_judge_differs_from_every_model_the_harnesses_generate_with():
    """The committed config keeps the judge apart from the node models and the E4 agent."""
    judge_model = models_config()["judge_model"]
    generating_set = set(models_config()["nodes"].values())
    generating_set.add(load_config("eval/e4.yaml")["model"])
    assert_independent_judge(judge_model, generating_set)


# ============= Judge selection =============


def test_selection_takes_the_first_candidate_that_did_not_generate():
    """The preferred judge is used unless it generated the output, then the next one is."""
    candidates = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b"]

    assert select_independent_judge(["openai/gpt-oss-20b"], candidates) == "qwen/qwen3.8-27b"
    assert select_independent_judge(["qwen/qwen3.8-27b"], candidates) == "openai/gpt-oss-120b"
    assert select_independent_judge([" QWEN/qwen3.8-27b "], candidates) == "openai/gpt-oss-120b"


def test_selection_fails_when_no_candidate_is_independent_or_provenance_is_unknown():
    """Never pick a judge that graded its own model; never guess at unknown provenance."""
    candidates = ["a", "b"]
    with pytest.raises(JudgeIndependenceError, match="every candidate"):
        select_independent_judge(["a", "b"], candidates)
    with pytest.raises(JudgeIndependenceError, match="unknown"):
        select_independent_judge([], candidates)


def test_configured_judges_cover_every_compared_model():
    """For each compared model some configured judge differs, so E5 can grade every model."""
    for model in models_config()["comparison_models"]:
        assert select_independent_judge([model]) != model
