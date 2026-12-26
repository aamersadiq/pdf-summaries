"""Read the money unit that a table gives once, in a row's label or in a heading.

"NPAT ($000s) 18,529" is 18,529,000. These readings are only ever added to those of
`numbers.py`, and only a summary figure with a scale word or a currency mark may match one.
"""

import re
from collections.abc import Sequence
from decimal import Decimal

from pdfsum.checks.numbers import Figure

_DOLLAR = r"(?:A|AU|US|NZ|C)?\$(?:A|AU|US|NZ|C)?"
_QUOTE = "['\u2018\u2019]"
_DOLLARS = (
    r"of[ ](?:(?:Australian|US|United[ ]States|New[ ]Zealand|NZ|Canadian|Singapore)[ ])?dollars"
)
# Only the spellings seen in real announcements: "$m", "A$'000", "$US\u2019000", "US$ million".
# "$4.0 m" and "$000,000" are amounts, and "(m)" is metres. The group's name gives the scale.
_MONEY_UNIT = re.compile(
    rf"""
    (?<!\w)(?:
        {_DOLLAR}(?:(?P<thousand>{_QUOTE}?000s?(?![.,]?\d)|[ ]?thousands?)
                   |(?P<million>m|[ ]?million)
                   |(?P<billion>bn?))
      | in[ ](?:(?P<in_thousand>thousands)|(?P<in_million>millions))[ ]{_DOLLARS}
    )(?!\w)\)?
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
# Another unit in brackets: the figures after it on the line are not in the money unit. "(c)"
# is cents only after a word: at the start of a line it is an item, "(c) production".
_OTHER_UNIT = re.compile(
    rf"""
    \(\s*(?:cps|cpu|cents?|\u00a2|%|per[ ]cent|pp|bps|x|times|{_DOLLAR}|{_QUOTE}?000s?|no\.?|\#
           |m[23\u00b2\u00b3]?|km|ha|k?t|mt|k?oz|moz|g/t|ppm|days|months|years)\s*\)
  | (?<=[a-z)%][ ])\(c\)
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Item numbers, as in ASX's Appendix 5B. They look like amounts under a heading unit.
_GAP = r"[^\S\n]"
_ITEM = r"\d{1,2}(?:\.\d{1,2})*(?!\d|[.,]\d)(?:\([a-z]\))*"
_ALSO = (
    rf"{_GAP}*(?:(?:,|\+|&|and\b|or\b|to\b){_GAP}*(?:items?{_GAP}+)?{_ITEM}"
    rf"|[-\u2013]{_GAP}*(?=\d\.\d){_ITEM})"
)
_ITEM_NUMBER = re.compile(
    rf"""
    # At the start of a line and followed by words: "5.1 Bank", "8. Estimated", "8.2 (Payments".
    ^(?:{_GAP}|\))*{_ITEM}[.)]?{_GAP}+(?:[-\u2013\u2014]{_GAP}+)?\(?(?=[^\W\d_])
    # Later in a line only as "1.2 Payments": one digit, a point and a capital. "89.2 Costs" stays.
  | (?<=\s)[1-9]\.\d{{1,2}}{_GAP}+\(?(?=(?-i:[A-Z]))
    # "item 4.6", "items 8.1 to 8.3". "Significant items 12.5 8.1" is a row of amounts.
  | \bitem{_GAP}+{_ITEM}(?:{_ALSO})*
  | \bitems{_GAP}+{_ITEM}(?:{_ALSO})+
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)


def table_values(text: str, figures: Sequence[Figure]) -> set[Decimal]:
    """The added readings of the ``figures`` found in one page's ``text``.

    A unit with a figure after it on its line belongs to that row: it covers the figures up to
    the next unit. A unit with none is a heading: it covers the later lines, up to the next line
    with a money unit, but not item numbers ("5.1 Bank balances 15 9"). Never call this with
    more than one page: a heading ends with its page.
    """
    values: set[Decimal] = set()
    heading: Decimal | None = None
    for line in re.finditer(r"[^\n]+", text):
        money = list(_MONEY_UNIT.finditer(text, line.start(), line.end()))
        others = list(_OTHER_UNIT.finditer(text, line.start(), line.end()))
        row = [
            figure
            for figure in figures
            if line.start() <= figure.start < line.end()
            and not any(_is_part_of(unit, figure) for unit in money)
        ]
        items = list(_ITEM_NUMBER.finditer(text, line.start(), line.end()))
        for figure in row:
            before = [unit for unit in (*money, *others) if unit.end() <= figure.start]
            unit = max(before, key=lambda mark: mark.start(), default=None)
            if unit is None:
                is_item = any(item.start() <= figure.start < item.end() for item in items)
                scale = heading if figure.bare and not money and not is_item else None
            else:
                scale = _scale(unit) if figure.unscaled else None
            if scale is not None:
                values.add(figure.value * scale)
        if money:
            last = money[-1]
            heading = None if any(figure.start >= last.end() for figure in row) else _scale(last)
    return values


def _is_part_of(unit: re.Match[str], figure: Figure) -> bool:
    """The "000" of "$000", or a one-digit note mark written onto the unit: "($m)2"."""
    note_mark = figure.start == unit.end() and len(figure.text) == 1
    return note_mark or unit.start() <= figure.start < unit.end()


def _scale(unit: re.Match[str]) -> Decimal | None:
    """The scale of a money unit, or None for any other unit."""
    return _SCALES.get(unit.lastgroup or "")
