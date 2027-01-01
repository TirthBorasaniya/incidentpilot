"""Tests of the inspector's page: a click leads to the evidence, and a recording can neither run
code nor pass for one of the inspector's own labels."""

import re
import subprocess
import sys
from html.parser import HTMLParser

import pytest

from incidentpilot.inspector import page as page_module
from incidentpilot.inspector.page import render_page
from incidentpilot.inspector.readers import read_run
from incidentpilot.inspector.run import ERROR, OBSERVED, QUESTION, REFERENCE, SAID, Run, Step
from tests.unit.test_inspector_sources import (
    EXAMPLES_DIR,
    EXAMPLES_LIST,
    REPO_ROOT,
    findings,
    keys,
)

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
    "javascript:alert(4)",
    'https://example.com/"onmouseover="alert(5)',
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
    return Run(text, text, text, steps, text, (text,), text, text, url=text)


def shape(html: str) -> list[tuple[str, str]]:
    """The elements of a page in order, each with its class."""
    return [
        (name, attributes.get("class", "")) for name, attributes in Elements(html).elements_list
    ]


@pytest.mark.parametrize("text", HOSTILE_LIST)
def test_a_recording_adds_no_element_and_no_label(text):
    """Markup in a recording is text: without it, the page has the same elements and labels. Only a
    web address becomes a link."""
    html = render_page([hostile_run(text)], licenses=text)
    page = Elements(html)
    harmless = re.sub('[<>"&\u200b\u202a-\u202e]', " ", text)

    assert shape(html) == shape(render_page([hostile_run(harmless)], licenses=harmless))
    names = [name for name, _ in page.elements_list]
    assert names.count("script") == 1 and names.count("style") == 1 and "img" not in names
    for _, attributes in page.elements_list:
        assert not [name for name in attributes if name.startswith("on")]
        assert attributes.get("href", "#run-1").startswith(("#run-", "https://"))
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


def says_the_same(said: str, had: str) -> bool:
    """The same words, or one number that the statement rounds or writes as a percentage."""
    if keys(said) == keys(had):
        return True
    (written,), (exact,) = keys(said), keys(had)
    half_digit = 0.5 * 10 ** -len(written.partition(".")[2])
    return any(
        abs(float(exact) * factor - float(written)) <= half_digit + 1e-9 for factor in (1, 100)
    )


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
                assert says_the_same(said, had)


def test_the_example_page_names_every_source_and_license():
    """Each run says where it comes from, the copies link to their original at a fixed commit, and
    the page holds the notices that the licenses ask for."""
    licenses = (EXAMPLES_DIR / "LICENSES.md").read_text(encoding="utf-8")
    html = render_page([read_run(path) for path in EXAMPLES_LIST], licenses)
    links_list = [
        attributes["href"]
        for name, attributes in Elements(html).elements_list
        if name == "a" and attributes["href"].startswith("https://")
    ]

    assert html.count("MIT License") > 3
    for path in EXAMPLES_LIST:
        assert path.name in licenses
        assert "MIT License" in read_run(path).origin
    originals_list = [link for link in links_list if "/blob/" in link]
    assert len(originals_list) == 2
    assert all(re.search(r"/blob/[0-9a-f]{40}/", link) for link in originals_list)
    for holder in ("Microsoft Corporation.", "2024 Sierra", "2025 Sierra Research"):
        assert f"Copyright (c) {holder}" in html
    assert html.count("The above copyright notice and this permission notice shall be") == 3


def test_the_example_page_builds_without_installed_packages(tmp_path):
    """The Pages workflow installs nothing, so the standard library must be enough."""
    output = tmp_path / "site" / "index.html"
    command = [sys.executable, "-S", "scripts/inspect_run.py", "--output", str(output)]
    subprocess.run(command, cwd=REPO_ROOT, env={"PYTHONPATH": "src"}, check=True)

    assert output.read_text(encoding="utf-8").count('<section class="run"') == len(EXAMPLES_LIST)


def test_runs_of_one_group_stand_under_its_name():
    """The name is written once before its runs, and a run without a group gets none."""
    steps = (Step(0, QUESTION, "alert", "x"),)
    runs_list = [
        Run(name, f"run {name}", "o", steps, group=group)
        for name, group in (("a", ""), ("b", "<First>"), ("c", "<First>"), ("d", "Second"))
    ]
    html = render_page(runs_list)
    navigation = html[html.index("<nav") : html.index("</nav>")]

    assert re.findall(r"<p>(.*?)</p>|>(run \w)<", navigation) == [
        ("", "run a"),
        ("&lt;First&gt;", ""),
        ("", "run b"),
        ("", "run c"),
        ("Second", ""),
        ("", "run d"),
    ]


def test_a_page_of_other_runs_claims_no_license():
    """The licenses of the examples say nothing about runs of somebody else."""
    assert '<details class="licenses">' not in render_page([hostile_run("x")])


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
