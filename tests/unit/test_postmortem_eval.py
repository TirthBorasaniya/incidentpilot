"""Tests for E5 scoring: timeline match, claim share, judge rating and aggregation."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from incidentpilot.eval.judge import RootCauseRating
from incidentpilot.eval.manifest import FaultManifestEntry, expected_fields_for_fault
from incidentpilot.eval.postmortem_eval import (
    aggregate_postmortems,
    fault_description,
    incident_end_ts,
    score_postmortem,
)
from incidentpilot.graph.postmortem import expected_timeline, render_timeline, section_text

pytestmark = pytest.mark.unit

AUDIT_ROWS = [
    {"ts": "2026-10-01T12:00:10+00:00", "event": "alert_received"},
    {"ts": "2026-10-01T12:00:30+00:00", "event": "diagnosis", "detail": {"confidence": "high"}},
    {"ts": "2026-10-01T12:00:31+00:00", "event": "closed", "result": {"status": "diagnosed"}},
    {"ts": "2026-10-01T12:00:32+00:00", "event": "postmortem_written", "detail": {}},
]
STATS = {"claims_generated": 5, "claims_valid": 4, "fallback_sections": []}


def entry() -> FaultManifestEntry:
    return FaultManifestEntry(
        incident_id="compose-heldout-F3-00",
        fault_id="F3",
        backend="compose",
        split="heldout",
        seed=1,
        **expected_fields_for_fault("F3"),
    )


def postmortem_markdown(rows: list[dict]) -> str:
    return (
        "# Postmortem: inc\n\n## Timeline (UTC)\n\n"
        + render_timeline([row for row in rows if row["event"] != "postmortem_written"])
        + "\n\n## Root cause\n\nThe feature worker stopped.\n\n## Detection\n\nx\n"
    )


def judge_returning(rating: str | None):
    calls_list: list[tuple[str, str]] = []

    def judge(stated: str, fault: str) -> RootCauseRating | None:
        calls_list.append((stated, fault))
        return RootCauseRating(rating=rating, reason="r") if rating else None

    judge.calls_list = calls_list  # type: ignore[attr-defined]
    return judge


def test_section_text_returns_one_section_body():
    """Each section is cut at the next heading; a missing section is empty."""
    markdown = postmortem_markdown(AUDIT_ROWS)

    assert section_text(markdown, "Root cause") == "The feature worker stopped."
    assert section_text(markdown, "Detection") == "x"
    assert section_text(markdown, "Resolution") == ""


def test_expected_timeline_excludes_the_postmortem_events():
    """The postmortem cannot list its own writing, so those rows are not expected."""
    assert expected_timeline(AUDIT_ROWS) == [
        ("2026-10-01T12:00:10Z", "alert_received"),
        ("2026-10-01T12:00:30Z", "diagnosis"),
        ("2026-10-01T12:00:31Z", "closed"),
    ]


def test_fault_description_comes_from_the_manifest_only():
    """The judge sees the fault name, category and parameters, never the agent's output."""
    description = fault_description(entry())

    assert "F3" in description and "pipeline_stalled" in description
    assert "Feature worker crash" in description


def test_a_correct_postmortem_scores_on_every_axis():
    """Matching timeline, the claim counts, and the judge rating are all carried."""
    judge = judge_returning("correct")
    row = score_postmortem(postmortem_markdown(AUDIT_ROWS), AUDIT_ROWS, STATS, entry(), judge)

    assert row["timeline_exact_match"] is True
    assert (row["claims_generated"], row["claims_valid"]) == (5, 4)
    assert row["rating"] == "correct" and row["used_fallback"] is False
    assert judge.calls_list[0][0] == "The feature worker stopped."


def test_a_reordered_or_missing_event_breaks_the_timeline_match():
    """Order and completeness both matter."""
    markdown = postmortem_markdown(AUDIT_ROWS)
    judge = judge_returning("correct")
    swapped = [AUDIT_ROWS[1], AUDIT_ROWS[0], *AUDIT_ROWS[2:]]
    dropped = [row for row in AUDIT_ROWS if row["event"] != "diagnosis"]

    assert not score_postmortem(postmortem_markdown(swapped), AUDIT_ROWS, STATS, entry(), judge)[
        "timeline_exact_match"
    ]
    assert not score_postmortem(postmortem_markdown(dropped), AUDIT_ROWS, STATS, entry(), judge)[
        "timeline_exact_match"
    ]
    assert score_postmortem(markdown, AUDIT_ROWS, STATS, entry(), judge)["timeline_exact_match"]


def test_a_missing_judge_rating_is_unrated_not_incorrect():
    """A judge failure is counted separately and never as a wrong answer."""
    rows = [
        score_postmortem(postmortem_markdown(AUDIT_ROWS), AUDIT_ROWS, STATS, entry(), judge)
        for judge in (
            judge_returning("correct"),
            judge_returning("incorrect"),
            judge_returning(None),
        )
    ]
    metrics = aggregate_postmortems(rows)["root_cause_rating"]

    assert metrics["unrated"] == 1
    assert metrics["correct"]["successes"] == 1 and metrics["correct"]["total"] == 2
    assert metrics["incorrect"]["successes"] == 1 and metrics["partially_correct"]["successes"] == 0


def test_aggregation_pools_claims_and_counts_fallbacks():
    """The claim share is pooled over incidents; fallbacks are counted."""
    judge = judge_returning("correct")
    first = score_postmortem(postmortem_markdown(AUDIT_ROWS), AUDIT_ROWS, STATS, entry(), judge)
    second = score_postmortem(
        postmortem_markdown(AUDIT_ROWS[:-1]),
        AUDIT_ROWS,
        {"claims_generated": 3, "claims_valid": 3, "fallback_sections": ["summary"]},
        entry(),
        judge,
    )
    metrics = aggregate_postmortems([first, second])

    assert metrics["incidents"] == 2 and metrics["incidents_with_fallback"] == 1
    assert metrics["narrative_claims_valid"]["successes"] == 7
    assert metrics["narrative_claims_valid"]["total"] == 8
    assert metrics["timeline_exact_match"]["total"] == 2
    low, high = metrics["narrative_claims_valid"]["ci95"]
    assert low < 7 / 8 < high


def test_incident_end_falls_back_from_manifest_to_webhooks_to_a_margin():
    """The measured end is the manifest end, else the last arrival, else eval time plus a margin."""
    eval_ts = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    arrivals = [
        {"received_at": "2026-10-01T12:00:05+00:00"},
        {"received_at": "2026-10-01T12:03:00+00:00"},
    ]
    ended = datetime(2026, 10, 1, 12, 9, tzinfo=UTC)

    with_end = SimpleNamespace(entry=SimpleNamespace(ended_at=ended), webhooks_list=arrivals)
    without_end = SimpleNamespace(entry=SimpleNamespace(ended_at=None), webhooks_list=arrivals)
    nothing = SimpleNamespace(entry=SimpleNamespace(ended_at=None), webhooks_list=[])

    assert incident_end_ts(with_end, eval_ts) == ended
    assert incident_end_ts(without_end, eval_ts) == datetime(2026, 10, 1, 12, 3, tzinfo=UTC)
    assert incident_end_ts(nothing, eval_ts) == eval_ts + timedelta(seconds=600)
