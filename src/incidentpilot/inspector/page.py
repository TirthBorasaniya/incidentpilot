"""Writes runs as one HTML page: the agent's statements on the left, the steps on the right.

A recording is untrusted text. All of it is escaped, characters that change the reading order are
shown by their code, and a content security policy lets only this module's own style and script
run. The page loads nothing."""

import base64
import hashlib
import re
from collections.abc import Sequence
from html import escape
from pathlib import Path

from incidentpilot.inspector.run import (
    DONE,
    EMPTY,
    ERROR,
    OBSERVED,
    QUESTION,
    REFERENCE,
    SAID,
    Run,
    Step,
)
from incidentpilot.inspector.sources import Finding, Passage, Source, find_sources
from incidentpilot.inspector.statements import split_statements

# ============= Constants =============

ASSETS_DIR = Path(__file__).parent / "assets"
PROJECT_URL = "https://github.com/TirthBorasaniya/incidentpilot"
PREVIEW_CHARS = 90
# a step with a text this short is open from the start
SHORT_CHARS = 300
# control characters except tab and line feed, and characters that are invisible or reorder text
HIDDEN_PATTERN = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]"
)
# a citation of evidence that holds no result
CITED_TEXTS_DICT = {ERROR: ", which failed", EMPTY: ", which returned nothing"}
CITED_LEGEND = (
    '<li><span class="label observed">Cites step 3: match</span> the evidence that the agent names '
    "has the words, or the number, which may be rounded</li>"
)
KIND_LABELS_DICT = {
    OBSERVED: "seen in this run",
    ERROR: "failed",
    EMPTY: "returned nothing",
    DONE: "done",
}


# ============= Text =============


def visible(text: str) -> str:
    """One-line helper escaping a text for HTML and showing hidden characters by their code."""
    return escape(HIDDEN_PATTERN.sub(lambda match: f"[U+{ord(match[0]):04X}]", text))


def mark_passages(text: str, spans_dict: dict[int, tuple[int, int]]) -> str:
    """
    Escape a text and wrap every passage that a statement shares with a step.

    Parameters
    ----------
    text : str
        Text of the step or of the statement.
    spans_dict : dict[int, tuple[int, int]]
        Start and end of the passages in this text by their number on the page. They may overlap.

    Returns
    -------
    html : str
        The text in pieces; `data-p` of a piece lists the passages that it belongs to.
    """
    borders_list = sorted(
        {0, len(text), *(border for span in spans_dict.values() for border in span)}
    )
    pieces_list = []
    for start, end in zip(borders_list, borders_list[1:], strict=False):
        numbers_list = [
            str(number)
            for number, (first, last) in spans_dict.items()
            if first <= start and end <= last
        ]
        piece = visible(text[start:end])
        pieces_list.append(
            f'<span data-p="{" ".join(numbers_list)}">{piece}</span>' if numbers_list else piece
        )
    return "".join(pieces_list)


def step_list(numbers: Sequence[int]) -> str:
    """One-line helper writing "step 1" or "steps 1, 4 and 7"."""
    texts_list = [str(number) for number in numbers]
    if len(texts_list) == 1:
        return f"step {texts_list[0]}"
    return f"steps {', '.join(texts_list[:-1])} and {texts_list[-1]}"


# ============= Labels of a statement =============


class RunPage:
    """Builds the section of one run and keeps the passages that its statements refer to."""

    def __init__(self, run: Run, index: int):
        """
        Prepare the section.

        Parameters
        ----------
        run : Run
            The run.
        index : int
            Its position on the page.
        """
        self.run = run
        self.section_id = f"run-{index}"
        self.passages_dict: dict[int, Passage] = {}
        self.step_passages_dict: dict[int, list[int]] = {}

    def step_id(self, number: int) -> str:
        """One-line helper returning the element id of a step."""
        return f"{self.section_id}-step-{number}"

    def button(self, text: str, css_class: str, number: int, passages: Sequence[int] = ()) -> str:
        """
        Write a button that opens a step and marks passages in it.

        Parameters
        ----------
        text : str
            HTML inside the button.
        css_class : str
            Class of the button.
        number : int
            Step to open.
        passages : Sequence[int]
            Numbers of the passages to mark.

        Returns
        -------
        html : str
            The button.
        """
        marks = " ".join(str(passage) for passage in passages)
        return (
            f'<button type="button" class="{css_class}" data-step="{self.step_id(number)}" '
            f'data-passages="{marks}">{text}</button>'
        )

    def add_passages(self, source: Source) -> list[int]:
        """One-line helper numbering the passages of a source and keeping them for its step."""
        numbers_list = []
        for passage in source.passages:
            number = len(self.passages_dict) + 1
            self.passages_dict[number] = passage
            numbers_list.append(number)
        self.step_passages_dict.setdefault(source.number, []).extend(numbers_list)
        return numbers_list

    def place(self, source: Source) -> str:
        """One-line helper naming where a source is, for example "the runbook, step 3"."""
        names_dict = {
            QUESTION: f"the {self.run.question_name}",
            REFERENCE: f"the {self.run.reference_name}",
            ERROR: "an error",
        }
        name = visible(names_dict[source.kind])
        return f"{name}, step {source.number}" if source.number else name

    def labels(self, finding: Finding) -> tuple[list[str], str, list[int]]:
        """
        Write the labels of a statement.

        Parameters
        ----------
        finding : Finding
            Where the statement comes from.

        Returns
        -------
        labels_list : list[str]
            HTML of each label. A label with a source is a button that opens it.
        target : str
            Attributes that make the statement itself open its first source; empty without one.
        passages_list : list[int]
            Numbers of all its passages.
        """
        labels_list = []
        targets_list: list[tuple[int, list[int]]] = []
        cited_set = {source.number for source in finding.cited}
        for source in finding.cited:
            passages_list = self.add_passages(source)
            targets_list.append((source.number, passages_list))
            held = f": {'match' if passages_list else 'no match'}"
            text = f"Cites step {source.number}{CITED_TEXTS_DICT.get(source.kind, held)}"
            css_class = source.kind if passages_list or source.kind == ERROR else "plain"
            labels_list.append(
                self.button(text, f"label {css_class}", source.number, passages_list)
            )
        o_seen = any(
            source.kind == OBSERVED and source.passages
            for source in (*finding.sources, *finding.cited)
        )
        o_first = True
        for source in finding.sources:
            if source.number in cited_set or (o_seen and source.kind == QUESTION):
                continue
            passages_list = self.add_passages(source)
            targets_list.append((source.number, passages_list))
            if source.kind == OBSERVED:
                text = f"Seen in step {source.number}"
            elif o_seen:
                text = f"Partly from {self.place(source)}"
            else:
                text = f"{'Only in' if o_first else 'and in'} {self.place(source)}"
            o_first = False
            labels_list.append(
                self.button(text, f"label {source.kind}", source.number, passages_list)
            )
        for written, explanation in finding.computed:
            labels_list.append(
                f'<span class="label computed">Adds up: {visible(written)} = '
                f"{visible(explanation)}</span>"
            )
        if finding.missing:
            values = ", ".join(visible(value) for value in finding.missing)
            labels_list.append(f'<span class="label missing">In no earlier step: {values}</span>')
        for tool in finding.silent_tools:
            count = len(tool.numbers)
            calls = {1: "its only call", 2: "both calls"}.get(count, f"all {count} calls")
            result = "failed" if tool.kind == ERROR else "returned nothing"
            text = f"Names {visible(tool.word)}, but {calls} {result} ({step_list(tool.numbers)})"
            labels_list.append(self.button(text, f"label {tool.kind}", tool.numbers[0]))
            targets_list.append((tool.numbers[0], []))
        if not targets_list:
            return labels_list, "", []
        number, first_list = next((item for item in targets_list if item[1]), targets_list[0])
        marks = " ".join(str(passage) for passage in first_list)
        target = f'data-step="{self.step_id(number)}" data-passages="{marks}"'
        return labels_list, target, [mark for _, marks_list in targets_list for mark in marks_list]

    # ============= Columns =============

    def message(self, index: int) -> tuple[str, set[int]]:
        """
        Write one message of the agent as a list of statements.

        Parameters
        ----------
        index : int
            Position of the message in the run's steps.

        Returns
        -------
        html : str
            The message.
        used_set : set[int]
            Numbers of the observed steps that its statements refer to.
        """
        step = self.run.steps[index]
        items_list = []
        used_set: set[int] = set()
        heading = ""
        for statement in split_statements(step.text):
            if statement.label != heading:
                heading = statement.label
                items_list.append(f'<li class="heading">{visible(heading)}</li>')
            if statement.o_question:
                items_list.append(f"<li><p>{visible(statement.text)}</p></li>")
                continue
            finding = find_sources(statement.text, self.run.steps[:index], step.text)
            used_set |= {
                source.number
                for source in (*finding.sources, *finding.cited)
                if source.kind == OBSERVED
            }
            labels_list, target, passages_list = self.labels(finding)
            shared_list = [(number, self.passages_dict[number]) for number in passages_list]
            text = mark_passages(
                statement.text,
                {
                    number: (item.statement_start, item.statement_end)
                    for number, item in shared_list
                },
            )
            if not labels_list:
                items_list.append(f"<li><p>{text}</p></li>")
                continue
            words = (
                f'<button type="button" class="words" {target}>{text}</button>'
                if target
                else f"<p>{text}</p>"
            )
            items_list.append(
                f'<li class="statement {finding.state}">{words}'
                f'<p class="labels">{" ".join(labels_list)}</p></li>'
            )
        cost = f" <small>{visible(step.cost_text)}</small>" if step.cost_text else ""
        return (
            f"<h4>Step {step.number}{cost}</h4>\n<ul>\n" + "\n".join(items_list) + "\n</ul>",
            used_set,
        )

    def step(self, step: Step) -> str:
        """One-line helper writing a step that opens and closes."""
        labels_dict = {
            **KIND_LABELS_DICT,
            QUESTION: self.run.question_name,
            REFERENCE: self.run.reference_name,
        }
        preview = " ".join(step.text.split())[:PREVIEW_CHARS]
        call = f'<p class="call">{visible(step.arguments)}</p>' if step.arguments else ""
        cost = f"<small>{visible(step.cost_text)}</small>" if step.cost_text else ""
        shown_name = "" if step.name == labels_dict[step.kind] else step.name
        full_name = f"{step.cited_as} {shown_name}".strip()
        name = f"<b>{visible(full_name)}</b> " if full_name else ""
        shared_list = [
            (number, self.passages_dict[number])
            for number in self.step_passages_dict.get(step.number, [])
        ]
        body = mark_passages(
            step.text, {number: (item.step_start, item.step_end) for number, item in shared_list}
        )
        o_open = len(step.text) <= SHORT_CHARS
        return (
            f'<details class="step {step.kind}" id="{self.step_id(step.number)}"'
            f"{' open' if o_open else ''}>\n"
            f'<summary><span class="number">{step.number}</span> {name}'
            f'<span class="label {step.kind}">{visible(labels_dict[step.kind])}</span> {cost}'
            f'<span class="preview">{visible(preview)}</span></summary>\n'
            f"{call}<pre>{body}</pre>\n</details>"
        )

    def section(self) -> str:
        """
        Write the section of the run.

        Returns
        -------
        html : str
            Title, what is known, the agent's statements, and the steps.
        """
        messages_list = []
        used_set: set[int] = set()
        for index, step in enumerate(self.run.steps):
            if step.kind == SAID:
                html, message_used_set = self.message(index)
                messages_list.append(html)
                used_set |= message_used_set
        unused_list = [
            step for step in self.run.steps if step.kind == OBSERVED and step.number not in used_set
        ]
        unused = " ".join(
            self.button(f"Step {step.number}: {visible(step.name)}", "label observed", step.number)
            for step in unused_list
        )
        # any other address in a recording, such as javascript:, stays out of the page
        o_link = self.run.url.startswith("https://")
        link = f' <a href="{visible(self.run.url)}">Original</a>' if o_link else ""
        facts_list = [("Result", visible(self.run.outcome))]
        facts_list.append(("Source", visible(self.run.origin) + link))
        facts_list += [("Missing", visible(note)) for note in self.run.notes]
        facts = "\n".join(
            f"<div><dt>{name}</dt><dd>{html}</dd></div>" for name, html in facts_list if html
        )
        steps = "\n".join(self.step(step) for step in self.run.steps if step.kind != SAID)
        return (
            f'<section class="run" id="{self.section_id}" aria-label="{visible(self.run.title)}">\n'
            f"<h2>{visible(self.run.title)}</h2>\n<dl>\n{facts}\n</dl>\n"
            f'<div class="columns">\n<div class="said">\n<h3>What the agent said</h3>\n'
            + "\n".join(messages_list)
            + '\n</div>\n<div class="had">\n<h3>What it had to go on</h3>\n'
            + (
                f'<div class="unused"><p>Seen, but in no statement:</p><p>{unused}</p></div>\n'
                if unused
                else ""
            )
            + f"{steps}\n</div>\n</div>\n</section>"
        )


# ============= Page =============


def hash_source(text: str) -> str:
    """One-line helper returning the policy entry that allows exactly this inline text."""
    return f"'sha256-{base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()}'"


def footer(licenses: str) -> str:
    """One-line helper naming the project and, when there are any, the licenses of the runs."""
    texts = (
        '<details class="licenses"><summary>Sources and licenses of these runs</summary>'
        f"<pre>{visible(licenses)}</pre></details>\n"
        if licenses
        else ""
    )
    return (
        f'<footer>\n<p>Written by the run inspector of <a href="{PROJECT_URL}">IncidentPilot</a>, '
        f"MIT License.</p>\n{texts}</footer>\n"
    )


def run_links(runs_list: Sequence[Run]) -> str:
    """One-line helper writing a link to every run, below the name of its group when it has one."""
    lines_list = []
    group = ""
    for index, run in enumerate(runs_list, 1):
        if run.group != group:
            group = run.group
            lines_list.append(f"<p>{visible(group)}</p>")
        lines_list.append(f'<a href="#run-{index}">{visible(run.title)}</a>')
    return "\n".join(lines_list)


def render_page(runs_list: Sequence[Run], licenses: str = "") -> str:
    """
    Write the page.

    Parameters
    ----------
    runs_list : Sequence[Run]
        Runs in the order of the page. The first one is shown when the page opens.
    licenses : str
        Sources and licenses of the runs, for a page that is published.

    Returns
    -------
    html : str
        A complete document that needs no other file and no network.
    """
    style = (ASSETS_DIR / "page.css").read_text(encoding="utf-8")
    script = (ASSETS_DIR / "page.js").read_text(encoding="utf-8")
    sections = "\n".join(RunPage(run, index).section() for index, run in enumerate(runs_list, 1))
    policy = (
        f"default-src 'none'; style-src {hash_source(style)}; script-src {hash_source(script)}; "
        "base-uri 'none'; form-action 'none'"
    )
    o_cites = any(step.cited_as for run in runs_list for step in run.steps)
    intro = (ASSETS_DIR / "intro.html").read_text(encoding="utf-8")
    intro = intro.replace("<!-- cites -->\n", f"{CITED_LEGEND}\n" if o_cites else "")
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{policy}">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="description" content="Shows for each statement of an AI agent where its words '
        'come from: a result, a manual, the question, or nothing earlier.">\n'
        "<title>Where does each statement come from?</title>\n"
        f"<style>{style}</style>\n</head>\n<body>\n"
        + intro.replace("<!-- runs -->", run_links(runs_list))
        + f"<main>\n{sections}\n</main>\n{footer(licenses)}"
        '<button type="button" id="back" hidden>Back to the statement</button>\n'
        '<p id="said" role="status" class="hidden"></p>\n'
        f"<script>{script}</script>\n</body>\n</html>\n"
    )
