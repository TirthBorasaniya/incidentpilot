"""LLM judge used only by the evaluation: maps free-text diagnoses from the original graph
onto the shared category and action vocabulary, and rates postmortem root causes."""

from typing import Literal

from pydantic import BaseModel, Field

from incidentpilot.common.llm_client import LLMClient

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


# ============= Judge calls =============


def classify_legacy_diagnosis(
    llm_client: LLMClient,
    judge_model: str,
    diagnosis_text: str,
    categories_list: list[str],
    actions_list: list[str],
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

    Returns
    -------
    classification : LegacyClassification | None
        Mapping, or None when the judge output failed validation twice.
    """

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
    llm_client: LLMClient, judge_model: str, stated_root_cause: str, fault_description: str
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

    Returns
    -------
    rating : RootCauseRating | None
        Rating, or None when the judge output failed validation twice.
    """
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
