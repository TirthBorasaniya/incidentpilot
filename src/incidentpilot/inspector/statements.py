"""Splits an agent's answer into statements, keeping every character of it."""

import re
from dataclasses import dataclass

# ============= Constants =============

# a bullet or a list number, then a label such as "ROOT CAUSE:"
BULLET_PATTERN = re.compile(r"\s*(?:[-*•]\s+|\d{1,2}[.)]\s+|#+\s+)?")
LABEL_PATTERN = re.compile(r"[A-Z][A-Z ]{2,40}:\s*")
SENTENCE_END_PATTERN = re.compile(r"[.!?][\"')\]*`]*\s+(?=[\"'(\[*`#]*[A-Z0-9])")
ABBREVIATION_PATTERN = re.compile(r"(?:\b(?:e\.g|i\.e|etc|vs|no|mr|ms|mrs|dr)|\b[A-Za-z])\.$", re.I)


@dataclass(frozen=True)
class Statement:
    """
    One sentence or list item of an answer. `label` is the heading before it, such as
    "ROOT CAUSE". A question asserts nothing, so `o_question` ones are not looked up.
    """

    text: str
    label: str = ""
    o_question: bool = False


# ============= Splitting =============


def split_sentences(line: str) -> list[str]:
    """
    Split a line at sentence ends, not at abbreviations or initials.

    Parameters
    ----------
    line : str
        One line of an answer.

    Returns
    -------
    sentences_list : list[str]
        Sentences without the white space between them.
    """
    sentences_list = []
    start = 0
    for match in SENTENCE_END_PATTERN.finditer(line):
        if ABBREVIATION_PATTERN.search(line[start : match.start() + 1]):
            continue
        sentences_list.append(line[start : match.end()].strip())
        start = match.end()
    sentences_list.append(line[start:].strip())
    return [sentence for sentence in sentences_list if sentence]


def split_statements(answer: str) -> list[Statement]:
    """
    Split an answer into statements.

    Parameters
    ----------
    answer : str
        What the agent said.

    Returns
    -------
    statements_list : list[Statement]
        One item per sentence or list item, in order. A line that holds only a label gives the
        label to the lines below it.
    """
    statements_list: list[Statement] = []
    label = ""
    for line in answer.splitlines():
        rest = line[BULLET_PATTERN.match(line).end() :]  # type: ignore[union-attr]
        labelled = LABEL_PATTERN.match(rest)
        if labelled:
            label = labelled.group().strip().rstrip(":")
            rest = rest[labelled.end() :]
        for sentence in split_sentences(rest):
            o_question = sentence.rstrip("\"')*`").endswith("?")
            statements_list.append(Statement(sentence, label, o_question))
    return statements_list
