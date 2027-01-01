"""Tests of the run inspector: how it splits an answer, the sources it finds, and the example
runs."""

import ast
import json
import re
import sys
from pathlib import Path

import pytest

from incidentpilot.inspector.readers import read_messages, read_run
from incidentpilot.inspector.run import (
    EMPTY,
    ERROR,
    OBSERVED,
    QUESTION,
    REFERENCE,
    SAID,
    Run,
    Step,
)
from incidentpilot.inspector.sources import find_sources, tokenize
from incidentpilot.inspector.statements import split_statements

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES_DIR = REPO_ROOT / "examples" / "runs"
EXAMPLES_LIST = sorted(EXAMPLES_DIR.glob("*.json"))


def findings(run: Run) -> dict:
    """Every looked-up statement of a run with what was found for it."""
    return {
        statement.text: find_sources(statement.text, run.steps[:index], step.text)
        for index, step in enumerate(run.steps)
        if step.kind == SAID
        for statement in split_statements(step.text)
        if not statement.o_question
    }


def places(finding) -> dict[str, int]:
    return {source.kind: source.number for source in finding.sources}


def finding_of(run: Run, words: str):
    return next(finding for text, finding in findings(run).items() if words in text)


# ============= Statements =============


def test_an_answer_splits_into_sentences_and_items_under_their_label():
    """Bullets and list numbers go, labels move to the statements, questions are known as such."""
    answer = "ROOT CAUSE: It failed, e.g. No. 5. It is down.\nEVIDENCE:\n* load is 0.35\n2. Is it?"
    statements = split_statements(answer)

    assert [(item.label, item.text, item.o_question) for item in statements] == [
        ("ROOT CAUSE", "It failed, e.g. No. 5.", False),
        ("ROOT CAUSE", "It is down.", False),
        ("EVIDENCE", "load is 0.35", False),
        ("EVIDENCE", "Is it?", True),
    ]


@pytest.mark.parametrize("path", EXAMPLES_LIST, ids=lambda path: path.stem)
def test_no_word_of_an_answer_is_lost(path):
    """The statements hold every word that the agent said."""
    for step in read_run(path).steps:
        if step.kind == SAID:
            kept = " ".join(f"{item.label} {item.text}" for item in split_statements(step.text))
            assert set(re.findall(r"[A-Za-z]{2,}", step.text)) <= set(
                re.findall(r"[A-Za-z]{2,}", kept)
            )


# ============= Sources =============


def keys(text: str) -> list[str]:
    return [token.key for token in tokenize(text)]


@pytest.mark.parametrize(
    ("written", "other"),
    [
        ("$1,095.50", "1095.5"),
        ("5400s", "5400"),
        ("1-hour", "1 hour"),
        ("54.89999999999998", "54.90"),
        ("paypal_9497703", "PayPal 9497703"),
        ("exceeds", "exceeding"),
        ("#W2378156", "w2378156"),
        ("model\u2011server", "model-server"),
        ("30\u2011minute", "30 minute"),
    ],
)
def test_the_same_value_written_two_ways_is_one_word(written, other):
    """Separators, units, rounding noise, endings and a typographic hyphen do not hide a match."""
    if written.startswith("paypal"):
        assert keys(written)[1] == keys(other)[1] == "9497703"
    else:
        assert keys(written) == keys(other)


@pytest.mark.parametrize(
    ("written", "other"),
    [("9523456873", "9523456874"), ("0.35", "0.36"), ("retrain-005", "retrain-006"), ("12", "120")],
)
def test_similar_values_stay_apart(written, other):
    """Two ids that differ in one digit are two ids."""
    assert keys(written) != keys(other)


@pytest.mark.parametrize(
    ("said", "had"),
    [
        ("on May 17, 2024", '"date": "2024-05-17"'),
        ("on May 17th", '"date": "2024-05-17"'),
        ("on 17 May 2024", "Sept. 3, may 17, 2024"),
        ("on the 3rd of September", "2024-09-03T06:02:56"),
        ("at 5:00 PM", '"departure": "17:00:00"'),
        ("at 5pm", '"departure": "17:00:00"'),
        ("at 05:00 p.m. EST", "17:00"),
        ("at 12 AM", "00:00:00"),
        ("at 12:30 PM", "12:30:00+1"),
        ("at 6:02 AM", "2024-05-02T06:02:56"),
        ("at 06:02:56", "2024-05-02T06:02:56.120+00:00"),
        ("on May 27 and 28, 2024", "2024-05-27, 2024-05-28"),
        ("on May 20-21", "2024-05-20, 2024-05-21"),
    ],
)
def test_a_date_or_a_time_is_found_in_another_form(said, had):
    """The words for a day or an hour do not matter, and a shorter form is enough."""
    finding = find_sources(f"It leaves {said}.", [Step(1, OBSERVED, "search", had)])

    assert places(finding) == {OBSERVED: 1}
    assert finding.missing == ()


@pytest.mark.parametrize(
    ("said", "had", "missing"),
    [
        ("on May 18, 2024", "2024-05-17", ("May 18",)),
        ("on May 17, 2023", "2024-05-17", ("2023",)),
        ("on June 5", "2024-05-06", ("June 5",)),
        ("at 5:00 AM", "17:00:00", ("5:00 AM",)),
        ("at 06:02:57", "06:02:56", ("57",)),
        # the seconds and the offset of a time stamp are no source for a number or an hour
        ("with 56 bags at 00:00", "2024-05-02T06:02:56+00:00", ("56", "00:00")),
        ("from 10.0.0.5 in May 2023", "10.0.0.6 on 2024-05-10", ("10.0.0.5", "2023")),
        ("on May 27 and 29", "2024-05-27, 2024-05-28", ("29",)),
        # a count is no second day, and neither is an hour
        ("on May 27 and 3 bags may follow", "2024-05-27, 3 bags", ()),
        ("on May 7 - 9 AM", "2024-05-07 09:00:00", ()),
        ("when the other 2 may follow", "2 bags", ()),
    ],
)
def test_another_day_or_hour_is_still_reported(said, had, missing):
    """Only the part that differs is in no earlier step."""
    finding = find_sources(f"It leaves {said}.", [Step(1, OBSERVED, "search", had)])

    assert finding.missing == missing


def test_a_result_must_share_a_value_or_four_words():
    """Three common words, or a small number, connect nothing."""
    steps = [
        Step(1, OBSERVED, "query_logs", "the job was killed on node gpu-node-03 after 3 tries")
    ]

    assert places(find_sources("It ran on gpu-node-03.", steps)) == {OBSERVED: 1}
    assert places(find_sources("They say the job was killed.", steps)) == {OBSERVED: 1}
    assert find_sources("It took 3 days.", steps).sources == ()
    assert find_sources("Then the job was fine.", steps).sources == ()


def test_only_earlier_steps_count():
    """A result that arrives after a statement is not its source."""
    recording = {
        "messages": [
            {"role": "user", "content": "How much?"},
            {"role": "assistant", "content": "It costs 45.10."},
            {
                "role": "assistant",
                "tool_calls": [{"id": "c1", "function": {"name": "price", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": '{"price": 45.10}'},
            {"role": "assistant", "content": "It costs 45.10."},
        ]
    }
    steps = read_messages(recording)

    assert find_sources(steps[1].text, steps[:1]).missing == ("45.10",)
    assert places(find_sources(steps[3].text, steps[:3])) == {OBSERVED: 4}


def test_the_later_reading_and_the_earlier_text_win():
    """Of equal matches, the newest result and the first copy of a runbook are shown."""
    steps = [
        Step(1, OBSERVED, "price", "45.10"),
        Step(2, REFERENCE, "search", "restart the worker and wait"),
        Step(3, OBSERVED, "price", "45.10"),
        Step(4, REFERENCE, "search", "restart the worker and wait"),
    ]

    assert places(find_sources("It is 45.10, so restart the worker and wait.", steps)) == {
        OBSERVED: 3,
        REFERENCE: 2,
    }


def test_an_empty_result_is_no_source():
    """The text of an empty result only repeats what the agent asked for."""
    steps = [Step(1, EMPTY, "query_logs", "No matching log lines for pattern timeout-771.")]

    assert find_sources("The logs contain timeout-771.", steps).missing == ("timeout-771",)


def test_a_total_is_explained_only_by_known_amounts_that_add_up():
    """The right total of a message is computed, the wrong one is in no earlier step."""
    steps = [Step(1, OBSERVED, "order", "329.85 545.68 652.61")]
    message = "You paid {} for them:\n- 329.85\n- 545.68\n- 652.61"

    right = find_sources(
        message.format("$1,528.14").splitlines()[0], steps, message.format("1528.14")
    )
    wrong = find_sources(
        message.format("$1,528.04").splitlines()[0], steps, message.format("1528.04")
    )
    alone = find_sources("You paid 40.88, that is 27.42 + 13.46.", steps)

    assert right.computed == (("1,528.14", "329.85 + 545.68 + 652.61"),) and not right.missing
    assert wrong.missing == ("1,528.04",) and not wrong.computed
    # amounts that nothing earlier contains cannot vouch for their sum
    assert alone.missing == ("40.88", "27.42", "13.46")


def test_a_named_tool_without_a_result_is_reported():
    """A tool counts as silent when all its calls failed, and a word of the question never does."""
    failed = Step(1, ERROR, "query_prometheus", "timeout")
    answered = Step(2, OBSERVED, "query_prometheus", "0")
    question = Step(0, QUESTION, "alert", "Prometheus itself is down")
    claim = "Prometheus confirmed it."

    (tool,) = find_sources(claim, [failed]).silent_tools
    assert (tool.word, tool.kind, tool.numbers) == ("Prometheus", ERROR, (1,))
    assert find_sources(claim, [failed, answered]).silent_tools == ()
    assert find_sources(claim, [question, failed]).silent_tools == ()


# ============= Example runs =============


def test_the_retraining_report_repeats_the_runbook():
    """None of its statements has the words of the one log line that the agent saw."""
    run = read_run(EXAMPLES_DIR / "incidentpilot_retraining.json")
    found = findings(run)

    assert len(found) == 6
    assert all(places(finding)[REFERENCE] in (3, 4) for finding in found.values())
    assert all(OBSERVED not in places(finding) for finding in found.values())
    metric = finding_of(run, "Prometheus metric")
    assert [(tool.word, tool.numbers) for tool in metric.silent_tools] == [("Prometheus", (1,))]
    assert [step.number for step in run.steps if step.kind == OBSERVED] == [2]


def test_the_freshness_report_quotes_a_reading_that_no_query_returned():
    """The value that Prometheus is said to confirm is the alert's own."""
    run = read_run(EXAMPLES_DIR / "incidentpilot_feature_freshness.json")
    claim = finding_of(run, "Prometheus confirmed")

    assert places(claim) == {QUESTION: 0}
    assert [(tool.word, tool.kind) for tool in claim.silent_tools] == [("Prometheus", ERROR)]


def test_the_public_runs_show_a_wrong_count_and_a_wrong_total():
    """Both values that made the runs fail are in no earlier step; the correct ones are."""
    shirts = read_run(EXAMPLES_DIR / "tau_bench_retail_2.json")
    totals = read_run(EXAMPLES_DIR / "tau2_bench_retail_47.json")

    assert finding_of(shirts, "T-shirt options").missing == ("11",)
    assert places(finding_of(shirts, "part of order"))[OBSERVED] == 26
    assert finding_of(totals, "total refund amount").computed == (("1,095.55", "473.43 + 622.12"),)
    assert finding_of(totals, "the other items in the order").missing == ("1,528.04",)
    assert places(finding_of(totals, "not 3 days")) == {REFERENCE: 0}


def test_an_unknown_format_is_refused(tmp_path):
    """A file of another kind fails with its name instead of giving an empty page."""
    path = tmp_path / "other.json"
    path.write_text(json.dumps({"format": "spans"}))

    with pytest.raises(ValueError, match="other.json: unknown format 'spans'"):
        read_run(path)


# ============= Package =============


def test_the_inspector_needs_nothing_but_the_standard_library():
    """It can read runs of other agents without this project's settings or dependencies."""
    for path in (REPO_ROOT / "src/incidentpilot/inspector").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                top = name.split(".")[0]
                assert top in sys.stdlib_module_names or name.startswith("incidentpilot.inspector")
