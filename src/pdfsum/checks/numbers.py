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
_SCALE_WORDS = r"thousand|million|billion|mn|bn"
# What can follow a number to show it is a figure and not a year.
_FIGURE_TAIL = rf"[.,]\d|\s?%|\s?per\s?cent|\s?percent|\s?(?:{_SCALE_WORDS})\b|[kmb]\b"
# Things that look like figures but are not. Each match is blanked out before extraction.
_NOT_FIGURES = re.compile(
    "|".join(
        [
            rf"\b{_DAY}\s+(?:of\s+)?{_MONTH}",  # 30 June, 1st of December
            rf"\b{_MONTH}\s+{_DAY}\b(?![.,]?\d)(?!\s*(?:thousand|million|billion|mn|bn|[kmb])\b)",
            r"\b\d{1,2}/\d{1,2}/\d{2,4}\b",  # 30/06/2032
            r"\b\d{4}-\d{2}-\d{2}\b",  # 2032-06-30
            r"\b(?:19|20)\d{2}[-\u2013/]\d{2}\b",  # 2026-27
            # FY26, FY2026, FY 2026, FY26-27. A space is allowed only before a 4-digit year, and
            # not when that "year" is really a figure ("FY 2000 million", "FY 2000%").
            rf"\b(?:FY|CY|HY)(?:\d{{2}}(?:\d{{2}})?|\s\d{{4}}(?!{_FIGURE_TAIL}))(?:[-\u2013/]\d{{2,4}})?\b",
            r"\b[12]H(?:\d{2}(?:\d{2})?)?\b",  # 1H, 1H26, 2H2026 (never eats a later figure)
            r"\bH[12]\b",  # H1, H2
            r"\bQ[1-4]\b",  # Q1-Q4
        ]
    ),
    re.IGNORECASE,
)

# Active alphabetic currency codes of ISO 4217 (the published standard). Only these count, so
# an upper-case word such as DDH or AGM before a number is not mistaken for money.
_ISO_4217_CODES = frozenset(
    """AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN
    BWP BYN BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP
    GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS
    KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR
    MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF
    SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD
    TZS UAH UGX USD UYU UZS VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG""".split()
)
_CODES = "|".join(sorted(_ISO_4217_CODES))
_CURRENCY = rf"(?:A\$|AU\$|US\$|NZ\$|C\$|\$|\u20ac|\u00a3|(?-i:\b(?:{_CODES})\b))"
_NUMBER = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_SCALE = rf"\s?(?:{_SCALE_WORDS}|m|b|k)\b"
_FIGURE = re.compile(
    rf"""
    (?:(?<![\w.,])(?P<neg>[-\u2212]))?
    (?:(?P<cur1>{_CURRENCY})\s?)?
    (?P<open>\(\s*)?
    (?:(?P<cur2>{_CURRENCY})\s?)?
    (?<![\w.,])(?P<num>{_NUMBER})(?!\d)(?!(?:st|nd|rd|th)\b)
    (?:
        (?P<scale>{_SCALE})
      | (?P<pct>\s?%|\s?per\s?cent\b|\s?percent\b)
      | (?P<cents>c\b|\s?cents?\b)
    )?
    (?P<close>\s*\)(?P<scale2>{_SCALE})?)?
    """,
    re.IGNORECASE | re.VERBOSE,
)
# After a single letter "m", these show it means metres, not millions.
_UNIT_CUE = re.compile(
    r"\s*(?:@|g/t|%|ppm|downhole|deep|depth|RC\b|interval|metres?\b)", re.IGNORECASE
)
_SINGLE_LETTER_SCALES = {"k", "m", "b"}


class Figure(NamedTuple):
    text: str  # as written
    value: Decimal  # canonical
    start: int  # where it starts in the text
    other: tuple[Decimal, ...] = ()  # other readings, when "m" could mean metres or millions


def _canonical(value: Decimal) -> Decimal:
    value = value.normalize()
    return value.quantize(Decimal(1)) if value.as_tuple().exponent > 0 else value  # type: ignore[operator]


def _blank(match: re.Match[str]) -> str:
    return " " * len(match.group(0))


def _scale_of(
    text: str, scale: str | None, end: int, currency: bool
) -> tuple[Decimal | None, Decimal | None]:
    """The multiplier for a scale word, and the other multiplier when "m" is ambiguous.

    Single letters are strict: "12m" is millions, unless a unit cue follows ("12m @ 3 g/t");
    a spaced "5 m" is a scale only after a currency mark. A bare "m" with no currency and no
    cue could be metres, so it also gets the other reading.
    """
    if not scale:
        return None, None
    word = scale.strip().lower()
    multiplier = _SCALES[word]
    if word not in _SINGLE_LETTER_SCALES:
        return multiplier, None
    if currency:  # money wins over any unit cue: "$5m RC drilling" is five million dollars
        return multiplier, None
    if _UNIT_CUE.match(text, end):
        return None, None
    if scale[0].isspace():
        return None, (multiplier if word == "m" else None)
    return multiplier, (Decimal(1) if word == "m" else None)


def extract_figures(text: str) -> list[Figure]:
    """Every figure in the text, as written and in canonical form, in order."""
    cleaned = _NOT_FIGURES.sub(_blank, text)
    figures: list[Figure] = []
    for match in _FIGURE.finditer(cleaned):
        number = match.group("num")
        currency = bool(match.group("cur1") or match.group("cur2"))
        scale_text = match.group("scale") or match.group("scale2")
        scale_end = match.end("scale") if match.group("scale") else match.end("scale2")
        cents = match.group("cents")
        percent = match.group("pct")
        # Accounting style only: the bracket must hold just the number, "(3.4)". A bracket that
        # starts with a currency mark or a word is an aside, "(XOF 14.25 billion)".
        brackets = bool(match.group("open") and match.group("close") and not match.group("cur2"))
        negative = bool(match.group("neg")) or brackets
        bare = not (currency or scale_text or cents or percent or brackets or negative)
        if bare and re.fullmatch(r"\d{4}", number) and _MIN_YEAR <= int(number) <= _MAX_YEAR:
            continue
        value = Decimal(number.replace(",", ""))
        multiplier, other = _scale_of(cleaned, scale_text, scale_end, currency)
        others: list[Decimal] = []
        if multiplier:
            value *= multiplier
        elif cents and not currency:
            value /= _HUNDRED
        if other is not None:
            others.append(Decimal(number.replace(",", "")) * other)
        sign = -1 if negative else 1
        figures.append(
            Figure(
                match.group(0).strip(),
                _canonical(value * sign),
                match.start("num"),
                tuple(_canonical(o * sign) for o in others),
            )
        )
    return figures


def extract_numbers(text: str) -> list[Decimal]:
    """Every figure in the text in canonical form, in order."""
    return [figure.value for figure in extract_figures(text)]
