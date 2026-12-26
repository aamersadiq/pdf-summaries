"""Read the money unit that a table gives once, in a row's label or in a heading.

"NPAT ($000s) 18,529" is 18,529,000. These readings are only ever added to those of
`numbers.py`, and only a summary figure with a scale word or a currency mark may match one.
"""

import re
from collections import deque
from collections.abc import Sequence
from decimal import Decimal

from pdfsum.checks.numbers import _MONTH, Figure

_DOLLAR = r"(?:A|AU|US|NZ|C)?\$(?:A|AU|US|NZ|C)?"
_QUOTE = "['\u2018\u2019]"
_DOLLARS = (
    r"of[ ](?:(?:Australian|US|United[ ]States|New[ ]Zealand|NZ|Canadian|Singapore)[ ])?dollars"
)
_NOTE_MARK = "[\u00b9\u00b2\u00b3\u2070\u2074-\u2079]*"  # raised digits
# The usual spellings: "$m", "A$'000", "$US\u2019000", "US$ million". The text before may run into
# the unit ("Consolidated$'000"), but not a number ("2026$'000", "2026A$'000"). "$4.0 m" and
# "$000,000" are amounts, and "(m)" is metres. The group's name gives the scale.
_MONEY_UNIT = re.compile(
    rf"""
    (?<!\d)(?<!\d[A-Z])(?<!\d[A-Z][A-Z])(?:
        {_DOLLAR}(?:(?P<thousand>(?:[ ]?{_QUOTE})?000s?(?![.,]?\d)|[ ]?thousands?)
                   |(?P<million>m|[ ]?million)
                   |(?P<billion>bn?))
      | \bin[ ](?:(?P<in_thousand>thousands)|(?P<in_million>millions))[ ]{_DOLLARS}
    ){_NOTE_MARK}(?!\w)\)?{_NOTE_MARK}
    """,
    re.IGNORECASE | re.VERBOSE,
)
_SCALES = {
    "thousand": Decimal(1_000),
    "in_thousand": Decimal(1_000),
    "million": Decimal(1_000_000),
    "in_million": Decimal(1_000_000),
    "billion": Decimal(1_000_000_000),
}
# Another unit in brackets: in a row, it ends the money unit; under a heading, its line is not in
# the heading's unit. "(c)" is cents only after a word: "(c) production" is an item.
_OTHER_UNIT = re.compile(
    rf"""
    \(\s*(?:cps|cpu|cents?|\u00a2|%|per[ ]cent|pp|bps|x|times|{_DOLLAR}|{_QUOTE}?000s?|no\.?|\#
           |m[23\u00b2\u00b3]?|km|ha|k?t|mt|k?oz|moz|g/t|ppm|days|months|years)\s*\)
  | (?:(?<=[a-z%][ ])|(?<=[a-z%]\)[ ]))\(c\)
    """,
    re.IGNORECASE | re.VERBOSE,
)
# A line with nothing but a cents unit is a heading of its own: "Cents", "(cps) (cps)".
_CENTS_HEADING = re.compile(
    r"(?:[\s().,]*(?:\b(?:cents|cps|cpu)\b(?: per (?:share|unit|security)\b)?|\u00a2))+"
    r"[\s().,]*",
    re.IGNORECASE,
)

# Item numbers, as in ASX's Appendix 5B. They look like amounts under a heading unit.
_GAP = r"[^\S\n]"
_ITEM = r"\d{1,2}(?:\.\d{1,2})*(?!\d|[.,]\d)(?:\([a-z]\))*"
_ALSO = (
    rf"{_GAP}*(?:(?:,|\+|&|and\b|or\b|to\b){_GAP}*(?:items?{_GAP}+)?{_ITEM}"
    rf"|[-\u2013](?=\d\.\d){_ITEM})"
)
_ITEM_NUMBER = re.compile(
    rf"""
    # At the start of a line and followed by words: "5.1 Bank", "8. Estimated", "8.2 (Payments".
    ^(?:{_GAP}|\))*{_ITEM}[.)]?{_GAP}+(?:[-\u2013\u2014]{_GAP}+)?\(?(?=[^\W\d_])
    # Later in a line only as "1.2 Payments": one digit, a point and a capital. "89.2 Costs" stays.
  | (?<=\s)[1-9]\.\d{{1,2}}{_GAP}+\(?(?=(?-i:[A-Z]))
    # References: "(item 4.6", "included in item 1", "items 8.1 to 8.3". "Exceptional item 45" and
    # "Significant items 12.5 8.1" are rows of amounts. The word before may end the line above.
  | (?:\(|\b(?:see|refer(?:{_GAP}+to)?|in|if|by|answer|equal)\s+)items?{_GAP}+{_ITEM}(?:{_ALSO})*
  | \bitems{_GAP}+{_ITEM}(?:{_ALSO})+
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)

# Numbers that name a period or a note: "1Q27", "Jun-26", "52 weeks", "see note 3". They are never
# money, and one after a unit does not make it a row's unit. When in doubt a number is an amount:
# - before a period word it must be whole, and the word plural, joined by a hyphen or after a 1. In
#   "120 Year to date", "45 Years to maturity" and "120 Quarter 2 45" it is an amount;
# - a note must be a reference, unlike "Convertible note 45".
_YEAR = r"[-\u2013/'\u2018\u2019]\d{2,4}\b"
_PERIOD = r"(?:week|month|mth|year|yr|quarter|day)"
_NOT_IN_LABEL = (
    rf"(?!(?:{_GAP}+|-)(?:to|on)\b)"
    rf"(?!{_GAP}+\d(?!\d{{0,2}}(?:{_GAP}+|-){_PERIOD}s?\b))"  # but "52 weeks 52 weeks" is two
)
_NOTE = r"\d{1,2}[a-z]?\b(?![.,]\d)"
_NOTES = rf"(?:note{_GAP}+{_NOTE}|notes{_GAP}+{_NOTE}(?:{_GAP}*(?:,|&|and\b){_GAP}*{_NOTE})*)"
_LABEL = re.compile(
    rf"""
    \b(?:\d{{1,2}}[QHM]\d{{2,4}}\b | [1-4][QH](?:{_YEAR}|\b) | [QH][1-4]{_YEAR} | FY{_YEAR})
  | \b(?:\d{{1,2}}-)?{_MONTH}{_YEAR}
  | (?<![\w.,])(?:\d{{1,3}}(?:\.?{_GAP}*{_PERIOD}s|-{_PERIOD}s?)
       |1{_GAP}+{_PERIOD}(?!(?:{_GAP}+|-)end(?:ed)?\b))\b{_NOT_IN_LABEL}
  | \(\s*\d{{1,2}}\s*{_PERIOD}s\s*\)  # the only one that may cross a line: "(3\nmonths)"
  | \b(?:see|refer(?:{_GAP}+to)?){_GAP}+{_NOTES}
  | \({_GAP}*{_NOTES}{_GAP}*\)
  | ^{_GAP}*note{_GAP}+{_NOTE}
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)


def table_values(text: str, figures: Sequence[Figure]) -> set[Decimal]:
    """The added readings of the ``figures`` found in one page's ``text``.

    A unit with a figure after it on its line belongs to that row: it covers the figures up to
    the next unit. A unit with none is a heading: it covers the later lines, up to the next line
    with a money unit or with only a cents unit. It leaves out item numbers ("5.1 Bank balances
    15 9") and lines with another unit in brackets. Never call this with more than one page: a
    heading ends with its page. The ``figures`` must be in the order of the text.
    """
    values: set[Decimal] = set()
    heading: Decimal | None = None
    labels = _positions(_LABEL, text)
    items = _positions(_ITEM_NUMBER, text)
    waiting = deque(figures)
    for line in re.finditer(r"[^\n]+", text):
        money = list(_MONEY_UNIT.finditer(text, line.start(), line.end()))
        others = list(_OTHER_UNIT.finditer(text, line.start(), line.end()))
        row: list[Figure] = []
        while waiting and waiting[0].start < line.end():
            figure = waiting.popleft()
            if figure.start not in labels and not any(_is_part_of(unit, figure) for unit in money):
                row.append(figure)
        if money:
            for figure in row:
                before = [unit for unit in (*money, *others) if unit.end() <= figure.start]
                scale = _scale(max(before, key=lambda unit: unit.start())) if before else None
                if scale is not None and figure.unscaled:
                    values.add(figure.value * scale)
            last = money[-1]
            heading = None if any(figure.start >= last.end() for figure in row) else _scale(last)
        elif _CENTS_HEADING.fullmatch(line.group()):
            heading = None
        elif heading is not None and not others:
            values.update(
                figure.value * heading
                for figure in row
                if figure.bare and figure.start not in items
            )
    return values


def _positions(pattern: re.Pattern[str], text: str) -> set[int]:
    """Every position in the ``text`` that a match of the ``pattern`` covers."""
    return {position for match in pattern.finditer(text) for position in range(*match.span())}


def _is_part_of(unit: re.Match[str], figure: Figure) -> bool:
    """The "000" of "$000", or a one-digit note mark written onto the unit: "($m)2"."""
    note_mark = figure.start == unit.end() and len(figure.text) == 1
    return note_mark or unit.start() <= figure.start < unit.end()


def _scale(unit: re.Match[str]) -> Decimal | None:
    """The scale of a money unit, or None for any other unit."""
    return _SCALES.get(unit.lastgroup or "")
