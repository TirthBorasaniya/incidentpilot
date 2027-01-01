"""Tests of reading the current agent's incidents: the agent runs with a scripted model, stores its
incident as in production, and the inspector reads it back."""

import copy
import json
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from incidentpilot.common.audit import get_incident, init_db, log_incident, read_model_calls
from incidentpilot.graph.build import build_graph
from incidentpilot.inspector.incident import cite, read_incident
from incidentpilot.inspector.page import render_page
from incidentpilot.inspector.readers import read_run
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
from incidentpilot.inspector.sources import find_sources
from tests.unit.graph_harness import make_deps, raw_alert
from tests.unit.test_inspector_sources import EXAMPLES_LIST, finding_of, places

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE_DICT = {"service": "model-server"}
# what Prometheus answers, by a part of the query; a text is the error of a rejected query
ANSWERS_DICT = {
    "errors_total[5m]": [{"metric": {"reason": "shape_mismatch"}, "value": [1, "187.4"]}],
    "changes(sandbox_model_version": "query timed out",
    "redis_up": [{"metric": {"service": "redis"}, "value": [1, "1"]}],
    "sandbox_model_version": [{"metric": SERVICE_DICT, "value": [1, "7"]}],
}
LOG_LINE = {
    "ts": "2026-10-01T11:58:30+00:00",
    "level": "ERROR",
    "service": "model-server",
    "event": "prediction failed for every request",
    "reason": "shape_mismatch",
}
REPLIES_DICT = {
    "summarize": {
        "summary": "Error rate rose to 31% (ev-1). Redis answers.",
        "findings": [
            {"text": "31.25% of requests failed", "evidence_ids": ["ev-1"]},
            {"text": "Predictions fail. 187 failed.", "evidence_ids": ["ev-2", "ev-6"]},
        ],
    },
    "hypothesize": {
        "hypotheses": [
            {
                "category": "bad_deploy",
                "rationale": "a new model version was loaded two minutes earlier",
                "evidence_ids": ["ev-3"],
            }
        ]
    },
    "test_plan": {"checks": [{"candidate_id": "c1", "hypothesis_index": 0}]},
    "assess": {
        "assessments": [{"hypothesis_index": 0, "status": "supported", "evidence_ids": ["ev-8"]}]
    },
    "diagnose": [
        {
            "root_cause_category": "bad_deploy",
            "summary": "Version 7 fails.",
            "claims": [{"text": "invented", "evidence_ids": ["ev-99"]}],
            "confidence": "high",
            "runbook_id": "model-rollback",
            "root_alert": "ServingErrorRateHigh",
        },
        {
            "root_cause_category": "bad_deploy",
            "summary": "The model version changed at 11:58, then 31% of the requests failed.",
            "claims": [
                {"text": "prediction failed for every request", "evidence_ids": ["ev-6"]},
                {"text": "the version changed once", "evidence_ids": ["ev-3"]},
                {"text": "the threshold of 0.05 was passed", "evidence_ids": ["ev-4"]},
                {"text": "42.5% of the requests failed", "evidence_ids": ["ev-1"]},
                {"text": "the feature worker is quiet", "evidence_ids": ["ev-7"]},
            ],
            "confidence": "high",
            "runbook_id": "model-rollback",
            "root_alert": "ServingErrorRateHigh",
        },
    ],
    "propose": {"option_index": 0, "rationale": "Roll back to the previous version (ev-3)."},
}


def prometheus(request: httpx.Request) -> httpx.Response:
    """Answer a query from the table, or with an error rate of 0.3125."""
    expr = request.url.params["query"]
    rate = {"metric": SERVICE_DICT, "values": [[1, "0.0021"], [2, "0.3125"]]}
    if request.url.path.endswith("query"):
        rate = {"metric": SERVICE_DICT, "value": [2, "0.3125"]}
    answer = next((value for part, value in ANSWERS_DICT.items() if part in expr), [rate])
    if isinstance(answer, str):
        return httpx.Response(503, json={"status": "error", "errorType": "t", "error": answer})
    return httpx.Response(200, json={"status": "success", "data": {"result": answer}})


def investigate(folder: Path, replies: dict | None = None) -> Path:
    """Let the agent handle one alert and return its database."""
    # a copy, because an answered list of replies is shorter afterwards
    replies = copy.deepcopy(replies or REPLIES_DICT)
    deps = make_deps(folder, replies, ["model-rollback", "redis-down"])
    deps.tool_context.prometheus_http = httpx.Client(transport=httpx.MockTransport(prometheus))
    (folder / "logs" / "model-server.jsonl").write_text(json.dumps(LOG_LINE) + "\n")
    init_db(deps.db_path)
    log_incident("inc-1", "ServingErrorRateHigh", {}, {}, db_path=deps.db_path)
    alert = raw_alert(
        "ServingErrorRateHigh",
        "model-server",
        annotations={"description": "Service model-server error rate is 0.30, threshold is 0.05."},
    )
    build_graph(o_approval=False).invoke(
        {"incident_id": "inc-1", "alerts_raw": [alert]}, config={"configurable": {"deps": deps}}
    )
    return deps.db_path


def read(database: Path) -> Run:
    return read_incident(get_incident("inc-1", database), read_model_calls("inc-1", database))


@pytest.fixture(scope="module")
def database(tmp_path_factory) -> Path:
    return investigate(tmp_path_factory.mktemp("incident"))


@pytest.fixture(scope="module")
def run(database) -> Run:
    return read(database)


# ============= Steps =============


def test_the_steps_follow_the_agent_in_order(run):
    """Alert, evidence, statements, further checks, runbooks: each before what rests on it."""
    names = [(step.kind, step.cited_as or step.name) for step in run.steps]

    assert names == [
        (QUESTION, "alert"),
        (OBSERVED, "ev-1"),
        (OBSERVED, "ev-2"),
        (ERROR, "ev-3"),
        (OBSERVED, "ev-4"),
        (OBSERVED, "ev-5"),
        (OBSERVED, "ev-6"),
        (EMPTY, "ev-7"),
        (SAID, "agent"),
        (SAID, "agent"),
        (OBSERVED, "ev-8"),
        (SAID, "agent"),
        (REFERENCE, "search_runbooks"),
        (SAID, "agent"),
        (REFERENCE, "runbook"),
        (SAID, "agent"),
    ]
    assert [step.number for step in run.steps] == list(range(len(run.steps)))


def test_a_step_shows_what_the_model_saw(run):
    """The summary of a result with its query, the alert without internal fields, the retrieved
    runbooks, and the text of the chosen one."""
    alert, rate, *_ = run.steps
    runbooks, excerpt = [step.text for step in run.steps if step.kind == REFERENCE]

    assert "threshold is 0.05" in alert.text and "fingerprint" not in alert.text
    assert rate.name == "query_prometheus" and rate.text.endswith("service=model-server=0.3125")
    assert "sandbox_requests_total" in rate.arguments
    assert runbooks.startswith("- model-rollback (bad_deploy)") and "redis-down" in runbooks
    assert excerpt.startswith("# Bad Model Deploy") and "## Contraindications" in excerpt
    assert "JSON schema" not in excerpt


def test_each_model_call_keeps_what_it_used(run):
    """Attempts are added up, a rejected reply is named with its reason, and the call that chose
    the checks stands at the first of them."""
    costs = {step.number: step.cost_text for step in run.steps if step.cost_text}
    check = next(step for step in run.steps if step.cited_as == "ev-8")
    diagnosis = next(step for step in run.steps if "DIAGNOSIS" in step.text)

    assert len(costs) == 6
    assert costs[check.number].startswith("100 tokens in, 50 out")
    assert costs[diagnosis.number].startswith("200 tokens in, 100 out")
    assert "first reply rejected: claims[0] cites unknown evidence ids" in costs[diagnosis.number]


def test_the_facts_say_how_it_ended_and_what_the_database_lacks(run):
    """The status, the diagnosis and the proposal are named, and so is the missing true cause."""
    assert run.title.startswith("IncidentPilot: ServingErrorRateHigh, ")
    assert "diagnosed" in run.outcome and "bad_deploy" in run.outcome
    assert "rollback_model" in run.outcome
    assert "openai/gpt-oss-20b, 7 calls, 1,050 tokens" in run.origin
    assert "true cause" in " ".join(run.notes)


# ============= Citations =============


def cited(run: Run, words: str) -> list[tuple[int, str, int]]:
    """Number, kind and count of shared passages of the steps that a statement cites."""
    finding = finding_of(run, words)
    return [(source.number, source.kind, len(source.passages)) for source in finding.cited]


def test_every_sentence_of_a_claim_keeps_its_citations(run):
    """A claim of two sentences cites the same evidence in both, and never twice."""
    text = run.steps[8].text

    assert "- Predictions fail. (ev-2, ev-6)\n- 187 failed. (ev-2, ev-6)" in text
    assert "31% (ev-1).\n" in text


def test_a_citation_with_a_typographic_hyphen_is_recognized():
    """A model writes ev-3 with a hyphen that keeps the line together. It is the same citation, no
    number that is missing everywhere, and it is not added a second time."""
    said = "Redis does not answer (ev\u20113)."
    steps = [
        Step(0, QUESTION, "alert", "ServiceDown"),
        Step(1, OBSERVED, "query_prometheus", "service=redis=0", cited_as="ev-3"),
    ]
    finding = find_sources(said, steps)

    assert [source.number for source in finding.cited] == [1] and finding.missing == ()
    assert cite(said, ["ev-3"]) == f"- {said}"


def test_a_citation_is_compared_with_the_evidence(run):
    """Same words, a rounded number or percentage, nothing in common, and evidence that is no
    reading."""
    assert cited(run, "prediction failed for every") == [(6, OBSERVED, 1)]
    assert cited(run, "31.25% of requests") == [(1, OBSERVED, 1)]
    assert cited(run, "Error rate rose to 31%") == [(1, OBSERVED, 1)]
    assert cited(run, "187 failed") == [(2, OBSERVED, 1), (6, OBSERVED, 0)]
    assert cited(run, "threshold of 0.05") == [(4, OBSERVED, 0)]
    assert cited(run, "the version changed once") == [(3, ERROR, 0)]
    assert cited(run, "the feature worker is quiet") == [(7, EMPTY, 0)]


def test_a_number_is_traced_without_or_against_the_citation(run):
    """An uncited percentage finds its reading, a number that the cited evidence lacks is found in
    the alert or in no earlier step, and an evidence id is never missing."""
    uncited = finding_of(run, "changed at 11:58")

    assert places(uncited) == {OBSERVED: 10} and uncited.missing == ("11:58",)
    assert places(finding_of(run, "threshold of 0.05")) == {QUESTION: 0}
    assert finding_of(run, "42.5%").missing == ("42.5",)
    assert finding_of(run, "31.25% of requests").missing == ()


@pytest.mark.parametrize(
    ("said", "had", "o_match"),
    [
        ("31%", "0.3125", True),
        ("0.2 percent", "0.0021", True),
        ("5.2 s", "5.2389", True),
        ("93.1%", "0.9312", True),
        ("93.1%", "93.1", True),
        ("7", "7", True),
        ("5.23 s", "5.2389", False),
        ("32%", "0.3125", False),
        ("3 replicas", "2.7", False),
        ("0.31", "31", False),
    ],
)
def test_only_the_digits_that_are_written_may_be_rounded(said, had, o_match):
    """A number matches its evidence at the precision of the statement, one digit only exactly."""
    evidence = Step(1, OBSERVED, "query_prometheus", f"rate: service={had}", cited_as="ev-1")
    (source,) = find_sources(f"It is {said} (ev-1).", [evidence]).cited

    assert bool(source.passages) == o_match


def test_a_single_digit_connects_only_a_cited_result():
    """One digit is in too many results to be a source without a citation."""
    evidence = Step(1, OBSERVED, "query_prometheus", "Redis answers: redis=1", cited_as="ev-1")

    assert find_sources("There is 1 alert.", [evidence]).sources == ()
    assert find_sources("There is 1 alert (ev-1).", [evidence]).cited[0].passages


def test_the_page_says_what_a_citation_holds(run):
    """Each citation is a button to its step, and a failed query is named as such."""
    html = render_page([run])
    said = html[html.index('<div class="said">') : html.index('<div class="had">')]

    def labels(words: str) -> list[str]:
        item = next(item for item in said.split("<li ") if words in re.sub("<[^>]*>", "", item))
        return re.findall(r'class="label [^"]*"[^>]*>([^<]*)<', item)

    assert labels("prediction failed for every") == ["Cites step 6: match"]
    assert labels("31.25% of requests") == ["Cites step 1: match"]
    assert labels("the version changed once") == ["Cites step 3, which failed"]
    assert labels("the feature worker is quiet") == ["Cites step 7, which returned nothing"]
    assert labels("threshold of 0.05") == ["Cites step 4: no match", "Only in the alert"]
    assert labels("42.5%") == ["Cites step 1: no match", "In no earlier step: 42.5"]
    assert "<b>ev-3 query_prometheus</b>" in html
    unused = re.search(r'<div class="unused">(.*?)</div>', html, re.DOTALL)[1]
    assert re.findall(r"Step (\d+):", unused) == ["5"]


def test_only_a_page_with_citations_explains_them(run):
    """The legend names the citation labels when a run has them."""
    assert "Cites step 3" in render_page([run])
    others_list = [read_run(path) for path in EXAMPLES_LIST if "compose" not in path.name]
    assert others_list and "Cites" not in render_page(others_list)


# ============= Unusual incidents =============


def test_a_run_without_a_usable_reply_shows_the_text_of_the_program(tmp_path):
    """When every reply is rejected, the text is marked as not written by the model."""
    run = read(investigate(tmp_path, dict.fromkeys(REPLIES_DICT, "not json")))
    said = [step for step in run.steps if step.kind == SAID]

    assert said and all("text by the program" in step.cost_text for step in said)
    assert "escalated" in run.outcome


@pytest.mark.parametrize(
    ("state", "outcome"),
    [
        (
            {
                "proposal": {
                    "action": "restart_service",
                    "params": {"service": "redis"},
                    "rationale": "Redis does not answer.",
                },
                "approval": {"decision": "approve"},
                "execution": {"ok": True},
                "verification": {"recovered": False},
            },
            'Proposed restart_service {"service": "redis"}. Decision approve. Executed. '
            "Not recovered.",
        ),
        (
            {"proposal": {"action": "escalate", "params": {}, "rationale": "budget exhausted."}},
            "Proposed escalate: budget exhausted.",
        ),
    ],
)
def test_the_outcome_tells_what_happened_after_the_proposal(state, outcome):
    """The decision, the execution and the check are named, and an escalation gives its reason,
    because the program may escalate without asking the model."""
    incident = {"id": "inc-3", "alert_name": "ServiceDown", "status": "x", "state_json": state}

    assert read_incident(incident, []).outcome == f"Status x. {outcome}"


def test_an_incident_that_stopped_early_can_be_read():
    """An alert without an investigation gives a page with the alert alone."""
    run = read_incident({"id": "inc-2", "alert_name": "ServiceDown", "status": "failed"}, [])

    assert [step.kind for step in run.steps] == [QUESTION]
    assert "ServiceDown" in render_page([run])


# ============= Command =============


def inspect(*arguments: object) -> subprocess.CompletedProcess:
    command = [sys.executable, "scripts/inspect_run.py", *(str(item) for item in arguments)]
    return subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=False)


def test_the_command_reads_an_incident_from_the_database(database, tmp_path):
    """`--incident` writes its page; an unknown id fails with the ids that exist."""
    output = tmp_path / "page.html"
    found = inspect("--incident", "inc-1", "--database", database, "--output", output)
    unknown = inspect("--incident", "inc-9", "--database", database, "--output", output)
    absent = inspect("--incident", "inc-1", "--database", tmp_path / "none.db", "--output", output)

    assert found.returncode == 0, found.stderr
    assert "Cites step 6: match" in output.read_text(encoding="utf-8")
    assert unknown.returncode != 0 and "inc-1" in unknown.stderr
    assert absent.returncode != 0 and "none.db" in absent.stderr
    assert not (tmp_path / "none.db").exists()
