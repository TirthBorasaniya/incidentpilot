"""Finds where the words of a statement occur in the earlier steps of a run.

Two texts share a passage when they have the same value (a number, an id, a day or a time) or the
same four words in a row. That shows where the words occur. It does not show that the statement is
true."""

import re
from collections import defaultdict
from collections.abc import Sequence, Set
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from itertools import combinations

from incidentpilot.inspector.moments import find_moments
from incidentpilot.inspector.run import EMPTY, ERROR, OBSERVED, QUESTION, REFERENCE, Step

# ============= Constants =============

# hyphens that models write for a plain one; each is one character, so positions stay the same
HYPHENS_DICT = str.maketrans({"\u2010": "-", "\u2011": "-"})
MIN_WORDS = 4
MIN_CONTENT_WORDS = 2
# a number with thousands separators; words joined to an id, address or decimal number
TOKEN_PATTERN = re.compile(
    r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|[A-Za-z0-9_]+(?:[.@+:'’-]+[A-Za-z0-9_]+)*"
)
NUMBER_PATTERN = re.compile(r"(\d+)(\.\d+)?(s|ms|h|kb|mb|gb|tb)?")
# "1-hour" is a number and a word, "paypal_9497703" a name and a number, "gpu-node-03" one id
TWO_TOKENS_PATTERN = re.compile(r"(\d+(?:\.\d+)?)-([A-Za-z]+)|([A-Za-z_]+)_(\d{4,})")
MAX_DECIMALS = 6
COMMON_WORDS_TEXT = (
    "a an and any are as at be been by can did do does for from had has have i if in is it its "
    "may more no not of on or our so that the their them there these they this to was we were "
    "which will with would you your"
)
COMMON_WORDS_SET = frozenset(COMMON_WORDS_TEXT.split())
# words in tool names that say nothing about what the tool reads
GENERIC_TOOL_WORDS_SET = frozenset(
    {"call", "check", "fetch", "find", "get", "list", "look", "post", "query", "read", "search"}
)
SOURCE_KINDS_LIST = [OBSERVED, ERROR, QUESTION, REFERENCE]


# ============= Words =============


@dataclass(frozen=True)
class Token:
    """A word or value. `key` is what two texts must share, `o_value` marks numbers and ids that
    identify a passage by themselves, `o_number` plain numbers."""

    key: str
    start: int
    end: int
    o_value: bool
    o_digit: bool
    o_number: bool


def stem(word: str) -> str:
    """One-line helper dropping an ending, so that "exceeds" and "exceeding" are one word."""
    for ending in ("ing", "ed", "es", "s"):
        if word.endswith(ending) and not word.endswith("ss") and len(word) - len(ending) >= 4:
            word = word[: -len(ending)]
            break
    return word[:-1] if word.endswith("e") and len(word) > 4 else word


def make_token(text: str, start: int) -> Token:
    """
    Build the token of one word.

    Parameters
    ----------
    text : str
        The word as written.
    start : int
        Its position in the text.

    Returns
    -------
    token : Token
        Numbers lose separators, trailing zeros, a unit and rounding noise; words lose their
        ending. A value has three digits, a decimal point, an at sign, or letters and digits
        together.
    """
    plain = re.sub(r"['’]s$", "", text.lower())
    if plain[0].isdigit():
        plain = plain.replace(",", "")
    number = NUMBER_PATTERN.fullmatch(plain)
    digits = sum(character.isdigit() for character in plain)
    if number:
        key, o_value = number[1], digits >= 3 or bool(number[2])
        if number[2]:
            # 54.89999999999998 is 54.9 after a computation
            key = f"{round(Decimal(number[1] + number[2]), MAX_DECIMALS):f}".rstrip("0").rstrip(".")
    elif digits:
        key, o_value = plain, True
    else:
        key, o_value = stem(plain), "@" in plain
    return Token(key, start, start + len(text), o_value, digits > 0, number is not None)


def word_tokens(text: str, start: int, end: int) -> list[Token]:
    """
    Split a part of a text without dates and times.

    Parameters
    ----------
    text : str
        The whole text.
    start : int
        Start of the part.
    end : int
        End of the part.

    Returns
    -------
    tokens_list : list[Token]
        Words and values in order.
    """
    tokens_list = []
    for match in TOKEN_PATTERN.finditer(text, start, end):
        joined = TWO_TOKENS_PATTERN.fullmatch(match.group())
        if joined is None:
            tokens_list.append(make_token(match.group(), match.start()))
            continue
        for group in range(1, 5):
            if joined[group]:
                tokens_list.append(make_token(joined[group], match.start() + joined.start(group)))
    return tokens_list


@lru_cache(maxsize=4096)
def tokenize(text: str) -> tuple[Token, ...]:
    """
    Split a text into tokens with their positions.

    Parameters
    ----------
    text : str
        Any text.

    Returns
    -------
    tokens : tuple[Token, ...]
        Tokens in order. A day and its year are two tokens, and so are a time and its seconds.
    """
    text = text.translate(HYPHENS_DICT)
    tokens_list = []
    position = 0
    for moment in find_moments(text):
        tokens_list += word_tokens(text, position, moment.start)
        tokens_list += [
            Token(part.key, part.start, part.end, part.o_value, o_digit=True, o_number=False)
            for part in moment.parts
        ]
        position = moment.end
    return (*tokens_list, *word_tokens(text, position, len(text)))


# ============= Shared passages =============


@dataclass(frozen=True)
class Passage:
    """The same words in a statement and in a step, as positions in both texts."""

    statement_start: int
    statement_end: int
    step_start: int
    step_end: int


def is_passage(tokens: Sequence[Token]) -> bool:
    """One-line helper: a run of shared words counts when it holds a value or four words."""
    content = sum(token.key not in COMMON_WORDS_SET for token in tokens)
    return any(token.o_value for token in tokens) or (
        len(tokens) >= MIN_WORDS and content >= MIN_CONTENT_WORDS
    )


def shared_runs(
    statement_tokens: Sequence[Token], step_tokens: Sequence[Token]
) -> list[tuple[int, int, int]]:
    """
    Find the longest runs of words that a statement shares with a step.

    Parameters
    ----------
    statement_tokens : Sequence[Token]
        Words of the statement.
    step_tokens : Sequence[Token]
        Words of the step.

    Returns
    -------
    runs_list : list[tuple[int, int, int]]
        `(position in the statement, position in the step, length)`, longest first, each covering
        words of the statement that no longer run covers.
    """
    positions_dict: dict[str, list[int]] = defaultdict(list)
    for index, token in enumerate(step_tokens):
        positions_dict[token.key].append(index)
    found_list = []
    for first, token in enumerate(statement_tokens):
        best = (0, 0)
        for position in positions_dict.get(token.key, []):
            length = 1
            while (
                first + length < len(statement_tokens)
                and position + length < len(step_tokens)
                and statement_tokens[first + length].key == step_tokens[position + length].key
            ):
                length += 1
            best = max(best, (length, -position))
        length, position = best[0], -best[1]
        if length and is_passage(statement_tokens[first : first + length]):
            found_list.append((first, position, length))
    covered_set: set[int] = set()
    runs_list = []
    for first, position, length in sorted(found_list, key=lambda run: (-run[2], run[0])):
        words_set = set(range(first, first + length))
        if words_set & covered_set:
            continue
        covered_set |= words_set
        runs_list.append((first, position, length))
    return runs_list


# ============= Sources of a statement =============


@dataclass(frozen=True)
class Source:
    """A step that shares passages with a statement, or that the statement cites."""

    kind: str
    number: int
    passages: tuple[Passage, ...]


@dataclass(frozen=True)
class SilentTool:
    """A tool that a statement names although none of its calls returned anything. `word` is the
    name as the statement writes it."""

    word: str
    kind: str
    numbers: tuple[int, ...]


@dataclass(frozen=True)
class Finding:
    """
    Where a statement comes from.

    `sources` has at most one step per kind. `cited` has every step that the statement cites, also
    those that share nothing with it. `computed` pairs a number of the statement with the sum or
    difference that gives it. `missing` lists numbers and ids that no earlier step contains and
    that are no such result. `silent_tools` lists tools that the statement names and that returned
    nothing.
    """

    sources: tuple[Source, ...] = ()
    cited: tuple[Source, ...] = ()
    computed: tuple[tuple[str, str], ...] = ()
    missing: tuple[str, ...] = ()
    silent_tools: tuple[SilentTool, ...] = ()

    @property
    def state(self) -> str:
        """
        `seen` when an observed result shares its words, `mixed` when a reference text shares
        others of them, `unseen` when only other steps do, and `open` when none does.
        """
        kinds_set = {source.kind for source in (*self.sources, *self.cited) if source.passages}
        if OBSERVED in kinds_set:
            return "mixed" if REFERENCE in kinds_set else "seen"
        return "unseen" if kinds_set else "open"


def same_numbers(
    statement: str,
    statement_tokens: Sequence[Token],
    step_tokens: Sequence[Token],
    o_cited: bool,
) -> list[tuple[int, int, int]]:
    """
    Find the numbers of a statement in a short result, also when the statement rounds them or
    writes a share as a percentage: "31%" is 0.3125.

    Parameters
    ----------
    statement : str
        One statement.
    statement_tokens : Sequence[Token]
        Its words.
    step_tokens : Sequence[Token]
        Words of the result.
    o_cited : bool
        The statement cites this result.

    Returns
    -------
    runs_list : list[tuple[int, int, int]]
        `(position in the statement, position in the step, 1)`. A single digit without a percent
        sign is close to too many numbers, so it counts only in a cited result, and exactly.
    """
    runs_list = []
    for first, token in enumerate(statement_tokens):
        written = NUMBER_PATTERN.fullmatch(
            statement[token.start : token.end].lower().replace(",", "")
        )
        if not token.o_number or written is None:
            continue
        o_percent = statement[token.end :].lstrip().startswith(("%", "percent"))
        o_rounded = o_percent or len(written[1] + (written[2] or "")) > 1
        if not (o_rounded or o_cited):
            continue
        # half of the last digit that is written
        tolerance = Decimal(5).scaleb(-len(written[2] or ".")) if o_rounded else Decimal(0)
        distances_list = [
            (abs(Decimal(other.key) * factor - Decimal(token.key)), position)
            for position, other in enumerate(step_tokens)
            if other.o_number
            for factor in ((1, 100) if o_percent else (1,))
        ]
        distance, position = min(distances_list, default=(Decimal(1), 0))
        if distance <= tolerance:
            runs_list.append((first, position, 1))
    return runs_list


def compare(statement: str, step: Step, o_cited: bool = False) -> tuple[Source, int, int]:
    """
    Compare a statement with one step.

    Parameters
    ----------
    statement : str
        One statement.
    step : Step
        An earlier step.
    o_cited : bool
        The statement cites this step.

    Returns
    -------
    source : Source
        The step with the passages that both share; none for a failed call that the agent cites and
        for an empty result, because these only repeat what was asked. Results that the agent
        cites by name are short, so there a rounded number counts too.
    values : int
        Shared numbers and ids.
    words : int
        Shared words.
    """
    o_citable = bool(step.cited_as)
    if step.kind == EMPTY or (step.kind == ERROR and o_citable):
        return Source(step.kind, step.number, ()), 0, 0
    statement_tokens, step_tokens = tokenize(statement), tokenize(step.text)
    runs_list = shared_runs(statement_tokens, step_tokens)
    shared_set = {index for first, _, length in runs_list for index in range(first, first + length)}
    values_set = {index for index in shared_set if statement_tokens[index].o_value}
    if o_citable:
        for run in same_numbers(statement, statement_tokens, step_tokens, o_cited):
            if run[0] not in shared_set:
                runs_list.append(run)
            values_set.add(run[0])
    passages = tuple(
        Passage(
            statement_tokens[first].start,
            statement_tokens[first + length - 1].end,
            step_tokens[position].start,
            step_tokens[position + length - 1].end,
        )
        for first, position, length in sorted(runs_list)
    )
    source = Source(step.kind, step.number, passages)
    return source, len(values_set), len(shared_set | values_set)


def best_source(
    statement: str, steps_list: Sequence[Step], kind: str, cited_set: Set[int] = frozenset()
) -> Source | None:
    """
    Choose the step of one kind that shares most with a statement.

    Parameters
    ----------
    statement : str
        One statement.
    steps_list : Sequence[Step]
        Steps before it.
    kind : str
        Kind of step to look at.
    cited_set : Set[int]
        Numbers of the steps that the statement cites.

    Returns
    -------
    source : Source | None
        The step that shares most values, then most words. Of two equal ones, a cited step, then
        the later reading of the system but the earlier text.
    """
    best_score, best = (0, 0, False), None
    for step in steps_list:
        if step.kind != kind:
            continue
        o_cited = step.number in cited_set
        source, values, words = compare(statement, step, o_cited)
        score = (values, words, o_cited)
        if source.passages and (score > best_score or (score == best_score and kind == OBSERVED)):
            best_score, best = score, source
    return best


def sum_of(value: Decimal, amounts_list: Sequence[Decimal]) -> str | None:
    """
    Explain a number as a sum or difference of amounts from the same message.

    Parameters
    ----------
    value : Decimal
        Number to explain.
    amounts_list : Sequence[Decimal]
        Amounts in the order of the message.

    Returns
    -------
    explanation : str | None
        For example "473.43 + 622.12". Only two amounts, or neighbours in the message, are tried:
        with more freedom almost any number would be a sum of something.
    """
    for first, second in combinations(amounts_list, 2):
        if first + second == value:
            return f"{first} + {second}"
        if abs(first - second) == value:
            return f"{max(first, second)} - {min(first, second)}"
    for start in range(len(amounts_list)):
        for end in range(start + 3, len(amounts_list) + 1):
            if sum(amounts_list[start:end]) == value:
                return " + ".join(str(amount) for amount in amounts_list[start:end])
    return None


def computed_values(message: str, known_set: set[str]) -> dict[str, str]:
    """
    Find the numbers of a message that follow from its other numbers.

    Parameters
    ----------
    message : str
        The whole message that a statement belongs to.
    known_set : set[str]
        Keys of every word in the earlier steps.

    Returns
    -------
    explanations_dict : dict[str, str]
        Key of a number to the sum or difference that gives it. A result can be part of the next
        one, as in a list of differences and their total. Counts and other small whole numbers are
        left out, because they are a sum of something by chance.
    """
    numbers_list = [token for token in tokenize(message) if token.o_number and token.o_value]
    explanations_dict: dict[str, str] = {}
    o_found = True
    while o_found:
        o_found = False
        accepted_list = [
            Decimal(token.key)
            for token in numbers_list
            if token.key in known_set or token.key in explanations_dict
        ]
        for token in numbers_list:
            if token.key in known_set or token.key in explanations_dict:
                continue
            explanation = sum_of(Decimal(token.key), accepted_list)
            if explanation is not None:
                explanations_dict[token.key] = explanation
                o_found = True
                break
    return explanations_dict


def tool_words(name: str) -> set[str]:
    """One-line helper returning the telling words of a name or text, in the singular."""
    return {
        word.rstrip("s") for word in re.split(r"[^a-z]+", name.lower()) if len(word) > 2
    } - GENERIC_TOOL_WORDS_SET


def silent_tools(statement: str, steps_list: Sequence[Step]) -> tuple[SilentTool, ...]:
    """
    Find tools that a statement names although every call of them failed or returned nothing.
    A word that the question uses too is about the subject, not about the tool.

    Parameters
    ----------
    statement : str
        One statement.
    steps_list : Sequence[Step]
        Steps before it.

    Returns
    -------
    tools : tuple[SilentTool, ...]
        One item per tool, with the numbers of its calls.
    """
    named_dict = {}
    for token in tokenize(statement):
        written = statement[token.start : token.end]
        named_dict[written.lower().rstrip("s")] = written
    answered_set = {
        word
        for step in steps_list
        if step.kind in (OBSERVED, REFERENCE)
        for word in tool_words(step.name)
    }
    asked_set = {
        word for step in steps_list if step.kind == QUESTION for word in tool_words(step.text)
    }
    silent_dict: dict[str, list[Step]] = defaultdict(list)
    for step in steps_list:
        if step.kind in (ERROR, EMPTY):
            silent_dict[step.name].append(step)
    found_list = []
    for name, calls_list in silent_dict.items():
        words_set = (tool_words(name) - answered_set - asked_set) & named_dict.keys()
        if words_set:
            kind = ERROR if any(step.kind == ERROR for step in calls_list) else EMPTY
            numbers = tuple(step.number for step in calls_list)
            found_list.append(SilentTool(named_dict[min(words_set)], kind, numbers))
    return tuple(found_list)


def find_sources(statement: str, steps_list: Sequence[Step], message: str | None = None) -> Finding:
    """
    Look up a statement in the steps before it.

    Parameters
    ----------
    statement : str
        One statement.
    steps_list : Sequence[Step]
        Steps before it.
    message : str | None
        The message that it belongs to; the statement alone when None.

    Returns
    -------
    finding : Finding
        Its sources, the steps it cites, the numbers that follow from others, the values that occur
        nowhere, and the silent tools it names. An empty result is no source, because it only
        repeats the call.
    """
    cited_dict = {step.cited_as.lower(): step for step in steps_list if step.cited_as}
    cited_list = [
        compare(statement, cited_dict[key], o_cited=True)[0]
        for key in dict.fromkeys(token.key for token in tokenize(statement))
        if key in cited_dict
    ]
    cited_set = {source.number for source in cited_list}
    sources_list = [
        best_source(statement, steps_list, kind, cited_set) for kind in SOURCE_KINDS_LIST
    ]
    found_set = {
        passage.statement_start
        for step in cited_dict.values()
        for passage in compare(statement, step)[0].passages
    }
    known_set = {
        token.key
        for step in steps_list
        if step.kind in SOURCE_KINDS_LIST
        for token in tokenize(step.text)
    }
    explanations_dict = computed_values(message or statement, known_set)
    unknown_dict = {
        token.key: statement[token.start : token.end]
        for token in tokenize(statement)
        if token.o_digit
        and token.key not in known_set
        and token.key not in cited_dict
        and token.start not in found_set
    }
    return Finding(
        sources=tuple(source for source in sources_list if source is not None),
        cited=tuple(cited_list),
        computed=tuple(
            (written, explanations_dict[key])
            for key, written in unknown_dict.items()
            if key in explanations_dict
        ),
        missing=tuple(
            written for key, written in unknown_dict.items() if key not in explanations_dict
        ),
        silent_tools=silent_tools(statement, steps_list),
    )
