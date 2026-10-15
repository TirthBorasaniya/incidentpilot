"""Pydantic models validating every LLM output in the graph (SPEC 4.3)."""

from typing import Literal

from pydantic import BaseModel, Field

# ============= Shared =============

Confidence = Literal["high", "medium", "low"]


class Claim(BaseModel):
    """A causal statement and the evidence ids that support it."""

    text: str = Field(min_length=1, max_length=400)
    evidence_ids: list[str] = Field(default_factory=list)


# ============= Node outputs =============


class EvidenceSummary(BaseModel):
    """Short summary of the gathered evidence with cited findings."""

    summary: str = Field(min_length=1, max_length=800)
    findings: list[Claim] = Field(default_factory=list, max_length=8)


class Hypothesis(BaseModel):
    """One candidate root cause."""

    category: str
    rationale: str = Field(min_length=1, max_length=400)
    evidence_ids: list[str] = Field(default_factory=list)


class HypothesisSet(BaseModel):
    """Up to three hypotheses."""

    hypotheses: list[Hypothesis] = Field(min_length=1, max_length=3)


class CheckChoice(BaseModel):
    """A targeted check chosen from the offered candidates."""

    candidate_id: str
    hypothesis_index: int = Field(ge=0, le=2)


class TestPlan(BaseModel):
    """Up to four targeted checks."""

    checks: list[CheckChoice] = Field(default_factory=list, max_length=4)


class HypothesisAssessment(BaseModel):
    """Status of one hypothesis after the targeted checks."""

    hypothesis_index: int = Field(ge=0, le=2)
    status: Literal["supported", "refuted", "unknown"]
    evidence_ids: list[str] = Field(default_factory=list)


class AssessmentSet(BaseModel):
    """Statuses of every hypothesis."""

    assessments: list[HypothesisAssessment] = Field(min_length=1, max_length=3)


class Diagnosis(BaseModel):
    """Structured diagnosis; claims must cite evidence ids that exist."""

    root_cause_category: str
    summary: str = Field(min_length=1, max_length=600)
    claims: list[Claim] = Field(min_length=1, max_length=8)
    confidence: Confidence
    runbook_id: str
    root_alert: str
    symptom_alerts: list[str] = Field(default_factory=list)


class ProposalChoice(BaseModel):
    """Index into the offered action options."""

    option_index: int = Field(ge=0)
    rationale: str = Field(min_length=1, max_length=400)


class PostmortemNarrative(BaseModel):
    """Narrative sections of a postmortem; every claim cites evidence."""

    summary: list[Claim] = Field(min_length=1, max_length=4)
    root_cause: list[Claim] = Field(min_length=1, max_length=4)
    detection: list[Claim] = Field(default_factory=list, max_length=4)
    resolution: list[Claim] = Field(default_factory=list, max_length=4)
    action_items: list[str] = Field(default_factory=list, max_length=6)
