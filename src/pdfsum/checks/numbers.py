"""Find the figures in a piece of text and give each one a canonical value.

Two spellings of the same figure get the same `Decimal`: `$25m`, `A$25.0 million` and
`25,000,000` are all 25000000. Years, dates and period labels are not figures and are
skipped. Numbers written as words ("six") are not found.
"""

import re
from decimal import Decimal
from typing import NamedTuple

_SCALES: dict[str, Decimal] = {
    "k": Decimal(1_000),
    "thousand": Decimal(1_000),
    "m": Decimal(1_000_000),
    "mn": Decimal(1_000_000),
    "million": Decimal(1_000_000),
    "b": Decimal(1_000_000_000),
    "bn": Decimal(1_000_000_000),
    "billion": Decimal(1_000_000_000),
}
_HUNDRED = Decimal(100)
_MIN_YEAR, _MAX_YEAR = 1900, 2100

_MONTH = (
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)\b\.?"
)
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
# Things that look like figures but are not. Each match is blanked out before extraction.
_NOT_FIGURES = re.compile(
    "|".join(
        [
            rf"\b{_DAY}\s+(?:of\s+)?{_MONTH}",  # 30 June, 1st of December
            rf"\b{_MONTH}\s+{_DAY}\b(?![.,]?\d)(?!\s*(?:thousand|million|billion|mn|bn|[kmb])\b)",
            r"\b\d{1,2}/\d{1,2}/\d{2,4}\b",  # 30/06/2032
            r"\b\d{4}-\d{2}-\d{2}\b",  # 2032-06-30
            r"\b(?:19|20)\d{2}[-\u2013/]\d{2}\b",  # 2026-27
            r"\b(?:FY|CY|HY)\s?\d{2,4}(?:[-\u2013/]\d{2,4})?\b",  # FY26, FY2026, FY26-27
            r"\b[12]H\s?(?:FY\s?)?\d{2,4}\b",  # 1H26, 2H26, 1H FY27
            r"\bH[12]\b(?:\s?(?:FY\s?)?\d{2,4}\b)?",  # H1, H2 FY26
            r"\bQ[1-4]\b",  # Q1-Q4
        ]
    ),
    re.IGNORECASE,
)

_CURRENCY = r"(?:A\$|AU\$|US\$|NZ\$|C\$|\$|\u20ac|\u00a3)"
_NUMBER = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_FIGURE = re.compile(
    rf"""
    (?P<cur1>{_CURRENCY})?\s?
    (?P<open>\(\s*)?
    (?P<cur2>{_CURRENCY})?\s?
    (?<![\w.,])(?P<num>{_NUMBER})(?!\d)(?!(?:st|nd|rd|th)\b)
    (?:
        (?P<scale>\s?(?:thousand|million|billion|mn|bn|m|b|k)\b)
      | (?P<pct>\s?%|\s?per\s?cent\b|\s?percent\b)
      | (?P<cents>c\b|\s?cents?\b)
    )?
    (?P<close>\s*\))?
    """,
    re.IGNORECASE | re.VERBOSE,
)


class Figure(NamedTuple):
    text: str  # as written
    value: Decimal  # canonical


def _canonical(value: Decimal) -> Decimal:
    value = value.normalize()
    return value.quantize(Decimal(1)) if value.as_tuple().exponent > 0 else value  # type: ignore[operator]


def _blank(match: re.Match[str]) -> str:
    return " " * len(match.group(0))


def extract_figures(text: str) -> list[Figure]:
    """Every figure in the text, as written and in canonical form, in order."""
    cleaned = _NOT_FIGURES.sub(_blank, text)
    figures: list[Figure] = []
    for match in _FIGURE.finditer(cleaned):
        number = match.group("num")
        currency = bool(match.group("cur1") or match.group("cur2"))
        scale, cents = match.group("scale"), match.group("cents")
        percent = match.group("pct")
        brackets = bool(match.group("open") and match.group("close"))
        bare = not (currency or scale or cents or percent or brackets)
        if bare and re.fullmatch(r"\d{4}", number) and _MIN_YEAR <= int(number) <= _MAX_YEAR:
            continue
        value = Decimal(number.replace(",", ""))
        if scale:
            value *= _SCALES[scale.strip().lower()]
        elif cents and not currency:
            value /= _HUNDRED
        if brackets:
            value = -value
        figures.append(Figure(match.group(0).strip(), _canonical(value)))
    return figures


def extract_numbers(text: str) -> list[Decimal]:
    """Every figure in the text in canonical form, in order."""
    return [figure.value for figure in extract_figures(text)]
