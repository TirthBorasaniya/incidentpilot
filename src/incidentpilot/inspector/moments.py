"""Finds dates and times in a text and gives each one key, however it is written.

A date consists of a day and a year, a time of a minute and its seconds. The parts are compared
apart: "May 17" is found in "2024-05-17", and of "May 17, 2023" only the year is not."""

import re
from dataclasses import dataclass

# ============= Constants =============

MONTHS_LIST = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
# inside an id, a path or a longer row of numbers there is no date
START = r"(?<![\w.-])(?<!\d:)"
YEAR = r"(?P<year>(?:19|20)\d\d)"
YEAR_AFTER = rf"(?:(?:,\s*|\s+){YEAR}(?!\d))?"
DAY = r"(?P<day>0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?"
NEXT_DAY = (
    r"(?:\s*(?:-|–|and|or|to|through)\s*(?P<next_day>[1-9]\d?)(?:st|nd|rd|th)?"
    r"(?!\w|[.:]\d|\s?[ap]\.?m\b))?"
)
MONTH = (
    r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|{may}|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?"
)
HALF = r"(?P<half>[ap])(?:m\b|\.m\b\.?)"
CLOCK = (
    r"(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)(?::(?P<second>[0-5]\d)(?:\.\d+)?)?"
    r"(?:Z|[+-]\d\d:?\d\d)?"
)
PATTERNS_LIST = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in [
        # 2024-05-17, 2024-05-17T06:02:56+00:00
        rf"{START}{YEAR}-(?P<month>0[1-9]|1[0-2])-(?P<day>0[1-9]|[12]\d|3[01])"
        rf"(?:T{CLOCK})?(?![\w-])",
        # May 17, May 17th, 2024, May 17 and 18
        rf"{START}{MONTH.format(may='may')}\s+{DAY}(?!\w|[.:]\d){NEXT_DAY}{YEAR_AFTER}",
        # 17 May 2024, 17th of May; "the other 2 may change" is no date
        rf"{START}{DAY}\s+(?:of\s+)?{MONTH.format(may='(?-i:May)')}{YEAR_AFTER}",
        # 17:00, 17:00:00, 5:00 PM
        rf"{START}{CLOCK}(?:\s?{HALF})?(?!\w|:\d)",
        # 5 PM, 5pm
        rf"{START}(?P<hour>0?[1-9]|1[0-2])\s?{HALF}",
    ]
]


# ============= Dates and times =============


@dataclass(frozen=True)
class Part:
    """A day, a year, a minute or the seconds after it. `o_value` marks a day or a minute, which
    identify a passage by themselves."""

    key: str
    start: int
    end: int
    o_value: bool


@dataclass(frozen=True)
class Moment:
    """A date or a time in a text with its parts in the order of the text."""

    start: int
    end: int
    parts: tuple[Part, ...]


def make_moment(match: re.Match[str]) -> Moment:
    """
    Build the parts of a date or a time.

    Parameters
    ----------
    match : re.Match[str]
        Match of one of the patterns.

    Returns
    -------
    moment : Moment
        The day without its year, a later day of the same month, the year as a plain number, the
        minute on a 24 hour clock, and seconds other than zero.
    """
    found_dict = {name: text for name, text in match.groupdict().items() if text is not None}
    parts_list = []
    if "day" in found_dict:
        name, day = found_dict["month"].lower(), int(found_dict["day"])
        month = int(name) if name.isdigit() else MONTHS_LIST.index(name[:3]) + 1
        first, last = sorted(["month", "day"], key=match.start)
        key = f"day {month:02d}-{day:02d}"
        parts_list.append(Part(key, match.start(first), match.end(last), True))
        # "May 27 and 3 bags" has one day and a count
        next_day = int(found_dict.get("next_day", 0))
        o_later = day < next_day <= 31
        if next_day:
            key = f"day {month:02d}-{next_day:02d}" if o_later else str(next_day)
            parts_list.append(Part(key, *match.span("next_day"), o_later))
    if "year" in found_dict:
        parts_list.append(Part(found_dict["year"], *match.span("year"), False))
    if "hour" in found_dict:
        hour = int(found_dict["hour"])
        if "half" in found_dict and hour <= 12:
            hour = hour % 12 + 12 * (found_dict["half"].lower() == "p")
        o_seconds = int(found_dict.get("second", 0)) > 0
        end = match.end("minute") if o_seconds else match.end()
        minute = f"minute {hour:02d}:{found_dict.get('minute', '00')}"
        parts_list.append(Part(minute, match.start("hour"), end, True))
        if o_seconds:
            parts_list.append(Part(f"second {found_dict['second']}", *match.span("second"), False))
    return Moment(match.start(), match.end(), tuple(sorted(parts_list, key=lambda p: p.start)))


def find_moments(text: str) -> list[Moment]:
    """
    Find the dates and times of a text.

    Parameters
    ----------
    text : str
        Any text.

    Returns
    -------
    moments_list : list[Moment]
        Dates and times in order. A date such as 05/06/2024 is left out, because the order of day
        and month differs between countries.
    """
    matches_list = [match for pattern in PATTERNS_LIST for match in pattern.finditer(text)]
    moments_list: list[Moment] = []
    for match in sorted(matches_list, key=lambda match: (match.start(), -match.end())):
        if not moments_list or match.start() >= moments_list[-1].end:
            moments_list.append(make_moment(match))
    return moments_list
