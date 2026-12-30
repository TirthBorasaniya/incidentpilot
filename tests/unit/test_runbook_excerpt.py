"""Tests of the runbook text that the model is given when it chooses the action."""

import re
from dataclasses import replace

import pytest

from incidentpilot.common.audit import init_db, log_incident
from incidentpilot.graph.build import build_graph
from incidentpilot.graph.nodes.decide import RUNBOOK_EXCERPT_CHARS, action_options
from incidentpilot.retrieval.runbooks import (
    LEFT_OUT_NOTE,
    NO_CONTRAINDICATIONS_NOTE,
    Runbook,
    load_runbooks,
    runbook_excerpt,
)
from tests.unit.graph_harness import make_deps, raw_alert
from tests.unit.test_graph import DIAGNOSIS, REPLIES

pytestmark = pytest.mark.unit

RUNBOOK_DICT = load_runbooks()
HEADING_PATTERN = re.compile(r"^#.*", re.MULTILINE)
# an item goes on over the indented lines below it
ITEM_START = re.compile(r"\n+(?=\S)")
# a runbook that allows only escalation leaves nothing to choose, so the model is not asked
CHOICE_RUNBOOKS_LIST = [
    runbook_id
    for runbook_id, runbook in RUNBOOK_DICT.items()
    if len(action_options(runbook, o_enable_allowlist=True)) > 1
]


def contraindications(runbook: Runbook) -> str:
    """The section as the runbook has it, or an empty text."""
    _, _, rest = runbook.body.partition("\n## Contraindications\n")
    return rest.split("\n## ")[0].strip()


def without_notes(excerpt: str) -> str:
    """The runbook's own text in an excerpt."""
    return re.sub(r"\n+\[.*\]", "", excerpt)


def choice_prompt(tmp_path, runbook: Runbook) -> str:
    """Investigate an incident that is diagnosed with this runbook, and return what the model was
    sent when it chose the action."""
    diagnosis = {**DIAGNOSIS, "runbook_id": runbook.runbook_id}
    deps = make_deps(tmp_path, {**REPLIES, "diagnose": diagnosis}, [runbook.runbook_id])
    deps.runbook_dict[runbook.runbook_id] = runbook
    init_db(deps.db_path)
    log_incident("inc-1", "FeatureStalenessHigh", {}, {}, db_path=deps.db_path)
    build_graph(o_approval=False).invoke(
        {"incident_id": "inc-1", "alerts_raw": [raw_alert("FeatureStalenessHigh", "model-server")]},
        config={"configurable": {"deps": deps}},
    )
    assert deps.scripted.tasks_list[-1] == "propose"
    return deps.scripted.requests_list[-1]["messages"][-1]["content"]


# ============= What the model is sent =============


@pytest.mark.parametrize("runbook_id", CHOICE_RUNBOOKS_LIST)
def test_the_model_sees_all_contraindications_or_that_there_are_none(tmp_path, runbook_id):
    """The section is in the prompt word for word, and a runbook without one is named as such."""
    runbook = RUNBOOK_DICT[runbook_id]
    prompt = choice_prompt(tmp_path, runbook)
    section = contraindications(runbook)

    assert section in prompt
    assert ("no Contraindications section" in prompt) == (not section)


def test_a_long_runbook_loses_other_text_and_says_so(tmp_path):
    """The long section gives way, everything else reaches the model as it is written."""
    runbook = RUNBOOK_DICT["model-rollback"]
    steps = "".join(f"{number}. Read panel {number}.\n" for number in range(6, 300))
    before, heading, after = runbook.body.partition("\n## Recommended Actions")
    prompt = choice_prompt(tmp_path, replace(runbook, body=f"{before}{steps}{heading}{after}"))

    assert len(steps) > RUNBOOK_EXCERPT_CHARS
    assert before.strip() in prompt and "6. Read panel 6.\n" in prompt
    assert f"{LEFT_OUT_NOTE}\n{heading}{after.rstrip()}" in prompt
    assert prompt.count(LEFT_OUT_NOTE) == 1 and "299" not in prompt


# ============= Excerpt =============


@pytest.mark.parametrize("runbook_id", sorted(RUNBOOK_DICT))
def test_a_runbook_that_fits_is_given_as_it_is_written(runbook_id):
    """Nothing is changed, and only a missing section adds a line."""
    runbook = RUNBOOK_DICT[runbook_id]
    body = runbook.body.strip()
    note = "" if contraindications(runbook) else f"\n\n{NO_CONTRAINDICATIONS_NOTE}"

    assert runbook_excerpt(runbook.body, len(body)) == body + note


@pytest.mark.parametrize("max_chars", [500, 1000, 1500, 2000])
def test_at_any_length_only_whole_items_of_other_sections_go(max_chars):
    """Every heading and all contraindications stay, and no item is cut in half."""
    for runbook in RUNBOOK_DICT.values():
        kept = without_notes(runbook_excerpt(runbook.body, max_chars))
        shortest = without_notes(runbook_excerpt(runbook.body, 0))

        assert contraindications(runbook) in kept
        assert HEADING_PATTERN.findall(kept) == HEADING_PATTERN.findall(runbook.body)
        assert set(ITEM_START.split(kept)) <= set(ITEM_START.split(runbook.body.strip()))
        assert len(kept) <= max(max_chars, len(shortest))


def test_contraindications_are_complete_beyond_the_limit():
    """They stay when they alone are longer than the limit, and all other text gives way."""
    rules = "\n".join(f"- Do not restart service {number}." for number in range(100))
    body = f"# Title\n\n## Symptoms\n- one\n- two\n\n## Contraindications\n{rules}\n"

    assert runbook_excerpt(body, 100) == (
        f"# Title\n\n## Symptoms\n{LEFT_OUT_NOTE}\n\n## Contraindications\n{rules}"
    )


@pytest.mark.parametrize(
    ("section", "o_missing"),
    [
        ("", True),
        ("## Contraindications\n", True),
        ("## Contraindications\n\n## Verification\n- none\n", True),
        ("## Contraindications\n\n- Do not restart.\n", False),
        ("## Contraindications\n  - Do not restart.\n", False),
        ("## CONTRAINDICATIONS:\nDo not restart.\n", False),
    ],
)
def test_a_missing_or_empty_section_is_named(section, o_missing):
    """The note stands exactly when the runbook gives no contraindications."""
    excerpt = runbook_excerpt(f"# Title\n\n## Symptoms\n- one\n\n{section}", 1000)

    assert (NO_CONTRAINDICATIONS_NOTE in excerpt) == o_missing
    assert ("Do not restart." in excerpt) == (not o_missing)
