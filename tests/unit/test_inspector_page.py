"""Tests of the inspector's page: a click leads to the evidence, and a recording can neither run
code nor pass for one of the inspector's own labels."""

import re
from html.parser import HTMLParser

import pytest

from incidentpilot.inspector import page as page_module
from incidentpilot.inspector.page import render_page
from incidentpilot.inspector.readers import read_run
from incidentpilot.inspector.run import ERROR, OBSERVED, QUESTION, REFERENCE, SAID, Run, Step
from tests.unit.test_inspector_sources import EXAMPLES_DIR, EXAMPLES_LIST, findings, keys

pytestmark = pytest.mark.unit

# ============= Hostile recordings =============

HOSTILE_LIST = [
    "<script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "</pre></details></section><script>alert(2)</script>",
    "<a href='javascript:alert(3)'>open</a>",
    "</style><style>.label{display:none}</style>",
    '<span class="label observed">Seen in step 1</span>',
    "\u202eseen in this run\u202c \u200b45.10",
]


class Elements(HTMLParser):
    """Collects every element of a page with its attributes, and the text outside of scripts."""

    def __init__(self, html: str):
        super().__init__()
        self.elements_list: list[tuple[str, dict[str, str]]] = []
        self.text_list: list[str] = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements_list.append((tag, {name: value or "" for name, value in attrs}))

    def handle_data(self, data):
        self.text_list.append(data)


def hostile_run(text: str) -> Run:
    """A run that carries the same text in every field a recording can fill."""
    steps = (
        Step(0, QUESTION, text, text),
        Step(1, OBSERVED, text, f"{text} id-4711", arguments=text, cost_text=text),
        Step(2, ERROR, text, text),
        Step(3, SAID, "agent", f"{text}. It is id-4711, says {text}, or 99.95.", cost_text=text),
    )
    return Run(text, text, text, steps, text, (text,), text, text)


def shape(html: str) -> list[tuple[str, str]]:
    """The elements of a page in order, each with its class."""
    return [
        (name, attributes.get("class", "")) for name, attributes in Elements(html).elements_list
    ]


@pytest.mark.parametrize("text", HOSTILE_LIST)
def test_a_recording_adds_no_element_and_no_label(text):
    """Markup in a recording is text: without it, the page has the same elements and labels."""
    html = render_page([hostile_run(text)])
    page = Elements(html)
    harmless = re.sub('[<>"&\u200b\u202a-\u202e]', " ", text)

    assert shape(html) == shape(render_page([hostile_run(harmless)]))
    names = [name for name, _ in page.elements_list]
    assert names.count("script") == 1 and names.count("style") == 1 and "img" not in names
    for _, attributes in page.elements_list:
        assert not [name for name in attributes if name.startswith("on")]
        assert attributes.get("href", "#run-1").startswith("#run-")
    assert not re.search("[\u200b\u202a-\u202e]", "".join(page.text_list))


def test_the_page_loads_nothing_and_runs_only_its_own_script():
    """The policy names the hashes of the one style and the one script, and allows nothing else."""
    html = render_page([read_run(path) for path in EXAMPLES_LIST])
    policy = re.search(r'Content-Security-Policy" content="([^"]*)"', html)[1]
    script = re.search(r"<script>(.*?)</script>", html, re.DOTALL)[1]
    style = re.search(r"<style>(.*?)</style>", html, re.DOTALL)[1]

    assert policy.startswith("default-src 'none'; ")
    assert "unsafe" not in policy and "http" not in policy
    assert page_module.hash_source(script) in policy and page_module.hash_source(style) in policy
    assert not re.search(r"\b(?:src|srcset|action)=|@import|url\(|innerHTML|fetch\(", html)


@pytest.mark.parametrize("path", EXAMPLES_LIST, ids=lambda path: path.stem)
def test_every_button_opens_a_step_and_marks_the_words_of_the_statement(path):
    """The step exists, and the marked passage says the same as the statement."""
    elements = Elements(render_page([read_run(path)])).elements_list
    ids_set = {attributes["id"] for _, attributes in elements if "id" in attributes}
    marked_set = {
        number
        for _, attributes in elements
        if "data-p" in attributes
        for number in attributes["data-p"].split()
    }
    buttons = [attributes for name, attributes in elements if "data-step" in attributes]

    assert buttons
    for attributes in buttons:
        assert attributes["data-step"] in ids_set
        assert set(attributes["data-passages"].split()) <= marked_set
    run = read_run(path)
    texts_dict = {step.number: step.text for step in run.steps}
    for statement, finding in findings(run).items():
        for source in finding.sources:
            for passage in source.passages:
                said = statement[passage.statement_start : passage.statement_end]
                had = texts_dict[source.number][passage.step_start : passage.step_end]
                assert keys(said) == keys(had)


def test_a_result_that_no_statement_uses_is_listed():
    """The log line of the retraining run is offered next to the answer that ignores it."""
    html = render_page([read_run(EXAMPLES_DIR / "incidentpilot_retraining.json")])
    unused = re.search(r'<div class="unused">(.*?)</div>', html, re.DOTALL)[1]

    assert re.findall(r"Step (\d+): (\w+)", unused) == [("2", "query_logs")]


def test_the_labels_name_each_kind_of_source():
    """A statement that mixes a reading with the runbook says so, and a tool that never answered
    is named with its calls."""
    steps = (
        Step(0, QUESTION, "alert", "worker-7 is late"),
        Step(1, OBSERVED, "query_logs", "worker-7 stopped at 11:52"),
        Step(2, REFERENCE, "search_runbooks", "restart the worker and wait"),
        Step(3, ERROR, "query_prometheus", "timeout"),
        Step(4, ERROR, "query_prometheus", "timeout"),
        Step(5, SAID, "agent", "restart the worker and wait for worker-7. Prometheus agrees."),
    )
    html = render_page([Run("r", "t", "o", steps, question_name="alert", reference_name="runbook")])
    said = html[html.index('<div class="said">') : html.index('<div class="had">')]

    assert re.findall(r'class="label \w+"[^>]*>([^<]*)<', said) == [
        "Seen in step 1",
        "Partly from the runbook, step 2",
        "Names Prometheus, but both calls failed (steps 3 and 4)",
    ]
