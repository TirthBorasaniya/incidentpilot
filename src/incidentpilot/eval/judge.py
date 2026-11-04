"""LLM judge used only by the evaluation: maps free-text diagnoses from the original graph
onto the shared category and action vocabulary, and rates postmortem root causes. Every
judge call is refused when the judge model generated the text it is asked to grade."""

from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, Field

from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.models import models_config

# ============= Schemas =============


class LegacyClassification(BaseModel):
    """Category and action chosen by the judge for one free-text diagnosis."""

    root_cause_category: str
    action: str
    params: dict = Field(default_factory=dict)


class RootCauseRating(BaseModel):
    """Judge rating of a stated root cause against the injected fault."""

    rating: Literal["correct", "partially_correct", "incorrect"]
    reason: str


# ============= Prompts =============

LEGACY_SYSTEM_PROMPT = """You map an incident diagnosis written in free text onto a fixed
vocabulary. You do not judge whether it is right. Choose the single category from the list
that best matches the stated ROOT CAUSE, and the single action from the list that best
matches the RECOMMENDED ACTION. If the recommended action is to investigate, notify, or hand
over to a human, choose escalate. Use params only for restart_service (service) and
scale_service (service, replicas)."""

ROOT_CAUSE_SYSTEM_PROMPT = """You grade the root cause stated in an incident postmortem
against the fault that was actually injected. Answer correct when the stated root cause
names the injected fault's mechanism, partially_correct when it names the affected
component but the wrong mechanism, and incorrect otherwise."""


# ============= Independence guard =============


class JudgeIndependenceError(RuntimeError):
    """Raised when the judge model is asked to grade output that it generated itself."""


def assert_independent_judge(judge_model: str, generating_models: Iterable[str]) -> None:
    """
    Fail if the judge model also generated the output it is about to grade.

    Parameters
    ----------
    judge_model : str
        Model that will act as judge.
    generating_models : Iterable[str]
        Every model that produced any part of the graded output. It must not be empty,
        because a judge call whose provenance is unknown cannot be shown to be independent.

    Raises
    ------
    JudgeIndependenceError
        If no generating model is given, or the judge is one of them. Comparison ignores
        case and surrounding whitespace.
    """
    generating_set = {model.strip().lower() for model in generating_models}
    if not generating_set:
        raise JudgeIndependenceError("refusing to judge output whose generating model is unknown")
    if judge_model.strip().lower() in generating_set:
        raise JudgeIndependenceError(
            f"judge model {judge_model!r} generated the output it was asked to grade"
        )


def select_independent_judge(
    generating_models: Iterable[str], candidates_list: list[str] | None = None
) -> str:
    """
    Choose the first candidate judge that did not generate the output to be graded.

    Parameters
    ----------
    generating_models : Iterable[str]
        Every model that produced any part of the output.
    candidates_list : list[str] | None
        Judges in order of preference; `judge_model` then `judge_fallback_models` of
        `configs/models.yaml` when None.

    Returns
    -------
    judge_model : str
        The first candidate that is not among the generating models.

    Raises
    ------
    JudgeIndependenceError
        If the generating model is unknown, or every candidate generated the output.
    """
    generating_set = {model.strip().lower() for model in generating_models}
    if not generating_set:
        assert_independent_judge("", [])
    if candidates_list is None:
        config_dict = models_config()
        candidates_list = [
            config_dict["judge_model"],
            *config_dict.get("judge_fallback_models", []),
        ]
    for candidate in candidates_list:
        if candidate.strip().lower() not in generating_set:
            return candidate
    raise JudgeIndependenceError("every candidate judge generated the output to be graded")


# ============= Judge calls =============


def classify_legacy_diagnosis(
    llm_client: LLMClient,
    judge_model: str,
    diagnosis_text: str,
    categories_list: list[str],
    actions_list: list[str],
    generated_by: Iterable[str],
) -> LegacyClassification | None:
    """
    Map a free-text diagnosis onto the category and action vocabulary.

    Parameters
    ----------
    llm_client : LLMClient
        Caching client.
    judge_model : str
        Model used as judge.
    diagnosis_text : str
        Diagnosis produced by the original graph.
    categories_list : list[str]
        Allowed root cause categories.
    actions_list : list[str]
        Allowed actions.
    generated_by : Iterable[str]
        Models that generated the diagnosis; the judge must not be one of them.

    Returns
    -------
    classification : LegacyClassification | None
        Mapping, or None when the judge output failed validation twice.

    Raises
    ------
    JudgeIndependenceError
        If the judge model generated the diagnosis, checked before any judge call.
    """
    assert_independent_judge(judge_model, generated_by)

    def check_vocabulary(classification: LegacyClassification) -> None:
        if classification.root_cause_category not in categories_list:
            raise ValueError(f"category must be one of {categories_list}")
        if classification.action not in actions_list:
            raise ValueError(f"action must be one of {actions_list}")

    messages = [
        {"role": "system", "content": LEGACY_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"Categories: {categories_list}\nActions: {actions_list}\n\n"
            f"Diagnosis:\n{diagnosis_text}",
        },
    ]
    parsed, _ = llm_client.structured(
        judge_model, messages, LegacyClassification, validator=check_vocabulary
    )
    return parsed


def rate_root_cause(
    llm_client: LLMClient,
    judge_model: str,
    stated_root_cause: str,
    fault_description: str,
    generated_by: Iterable[str],
) -> RootCauseRating | None:
    """
    Rate a stated root cause against the injected fault.

    Parameters
    ----------
    llm_client : LLMClient
        Caching client.
    judge_model : str
        Model used as judge.
    stated_root_cause : str
        Root cause section of the postmortem.
    fault_description : str
        Injected fault name, category, and parameters from the manifest.
    generated_by : Iterable[str]
        Models that generated the stated root cause; the judge must not be one of them.

    Returns
    -------
    rating : RootCauseRating | None
        Rating, or None when the judge output failed validation twice.

    Raises
    ------
    JudgeIndependenceError
        If the judge model generated the root cause, checked before any judge call.
    """
    assert_independent_judge(judge_model, generated_by)
    messages = [
        {"role": "system", "content": ROOT_CAUSE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"Injected fault:\n{fault_description}\n\n"
            f"Stated root cause:\n{stated_root_cause}",
        },
    ]
    parsed, _ = llm_client.structured(judge_model, messages, RootCauseRating)
    return parsed
