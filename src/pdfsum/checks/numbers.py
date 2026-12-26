"""Find the figures in a piece of text and give each one a canonical value.

Two spellings of the same figure get the same `Decimal`: `$25m`, `A$25.0 million` and
`25,000,000` are all 25000000; `14.0 cps`, `14 cents` and `$0.14` are all 0.14. Years,
dates and period labels are not figures and are skipped. Numbers written as words ("six")
are not found.
"""

import re
from decimal import ROUND_HALF_UP, Decimal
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
# A scale word at the start of the next line, "203.7 \nmillion": never a single letter, and never
# across a blank line.
_SCALE_BELOW = rf"[ \t]*\n[ \t]*(?:{_SCALE_WORDS})\b"
_FIGURE = re.compile(
    rf"""
    (?:(?<![\w.,])(?P<neg>[-\u2212]))?
    (?:(?P<cur1>{_CURRENCY})\s?)?
    (?P<open>\(\s*)?
    (?:(?P<cur2>{_CURRENCY})\s?)?
    (?<![\w.,])(?P<num>{_NUMBER})(?!\d)(?!(?:st|nd|rd|th)\b)
    (?:
        (?P<scale>{_SCALE})
      | (?P<below>{_SCALE_BELOW})
      | (?P<pct>\s?%|\s?per\s?cent\b|\s?percent\b)
      | (?P<cents>c\b|\s?cents?\b|(?P<cps>\s?(?:cps|cpu)\b|\s?¢(?!\w)))
    )?
    (?P<close>\s*\)(?:(?P<scale2>{_SCALE})|(?P<below2>{_SCALE_BELOW}))?)?
    """,
    re.IGNORECASE | re.VERBOSE,
)
# After a single letter "m", these show it means metres, not millions.
_UNIT_CUE = re.compile(
    r"\s*(?:@|g/t|%|ppm|downhole|deep|depth|RC\b|interval|metres?\b)", re.IGNORECASE
)
_SINGLE_LETTER_SCALES = {"k", "m", "b"}
# A note mark between an amount and its scale word: "$860 13\nmillion".
_NOTE_THEN_SCALE = re.compile(rf"[ \t]+\d{{1,2}}(?P<scale>{_SCALE_BELOW})", re.IGNORECASE)

# Words that say a figure is a loss, a decline or money paid out. "Used" alone is not one.
LOSS_WORDS = re.compile(
    r"\b(?:loss(?:es)?|deficits?|decreas\w*|declin\w*|fell|fall(?:s|en|ing)?|down|negative"
    r"|outflows?|lower|cash\s+used\s+(?:in|for)"
    r"|used\s+in\s+(?:operating|investing|financing)\s+activities)\b",
    re.IGNORECASE,
)
# What stands round a bracket in running text, on its line: a word before it, as in "Ltd (35%)" or
# "(\u201cEBRD\u201d) (17.5%)", and a comma, full stop, semicolon or lower-case word after it. "n/a"
# and "pp" are what a table cell may hold.
_WORD_BEFORE = re.compile(
    r"(?:^|(?<=[^\w.,]))[^\W\d_]+(?:['\u2019][^\W\d_]+)?[)\]\"'\u201d\u2019]*[ \t]*\Z"
)
_TEXT_AFTER = re.compile(r"[,.;]|[ \t]+(?!(?:n[/.]?[am]|pp|ppts?|pts?|bps|cps|x)\b)[a-z]+\b")
_SENTENCE_BREAK = re.compile(r"[.!?;](?=\s)|\n[ \t]*\n")

# A page that names a cents unit: a table often has it in the heading, "Dividend (cps) 14.0".
# A lone "c" is too common to count, and "per cent" is not a cents unit.
_CENTS_UNIT = re.compile(r"(?<![^\W\d_])(?:cents|cps|cpu)\b|¢", re.IGNORECASE)
# Marks that `_FIGURE` leaves outside its match, but that still show a number is not bare: extra
# spaces (never a line break: what follows is another row), a currency after the number, or a
# unit on the other end of a range.
_GAP = r"[ \t]"
_UNIT_AFTER = (
    rf"(?:{_GAP}*|-)(?:%|per{_GAP}*cent\b|percent\b|(?:{_SCALE_WORDS}|trillion|[kmb])\b"
    rf"|(?-i:(?:{_CODES})\b)|(?:[a-z]+{_GAP}+)?dollars?\b)"
)
_RANGE = rf"(?:[-\u2013\u2014]|{_GAP}+(?:[-\u2013\u2014]|to|and){_GAP}+)"
_NOT_BARE_AFTER = re.compile(
    rf"{_UNIT_AFTER}|{_RANGE}(?:{_NUMBER}){_UNIT_AFTER}"
    r"|(?!(?:c|cents?|cps|cpu)\b)[^\W\d_]",  # a unit written onto the number: "14kt"
    re.IGNORECASE,
)
_CURRENCY_BEFORE = re.compile(rf"{_CURRENCY}{_GAP}*", re.IGNORECASE)
_CURRENCY_RANGE_BEFORE = re.compile(
    rf"{_CURRENCY}{_GAP}*(?:{_NUMBER})(?:{_SCALE})?{_RANGE}", re.IGNORECASE
)


class Figure(NamedTuple):
    text: str  # as written
    value: Decimal  # canonical
    start: int  # where it starts in the text
    # Other readings, used on the source side only: "m" may be metres or millions, the scale word
    # may be on the next line, and "(35%)" may be an aside.
    other: tuple[Decimal, ...] = ()
    in_cents: bool = False  # written in cents, with no currency mark
    bracketed: bool = False  # negative only because of its brackets: "(3.4)", "(3.4 cents)"
    unscaled: bool = False  # no scale, percent, cents or other unit, but maybe a currency mark
    bare: bool = False  # unscaled, and no currency mark either
    # The number as it stands, when it has no mark or only cps, cpu or the cent sign: "14.0 cps"
    # is 0.14, and 14 here, because a summary and a table may give the unit once or not at all.
    plain: Decimal | None = None
    money: bool = False  # a scale word or a currency mark, and no percent or cents
    # What the last digit written stands for: 100,000 in "$18.5 million". None without a scale
    # word, or with one significant digit ("$20 million"): too rough to match a rounded number.
    precision: Decimal | None = None

    def rounded(self, values: set[Decimal]) -> set[Decimal]:
        """The ``values``, rounded half up as this figure is written, if it may be rounded."""
        step = self.precision
        if step is None:
            return values
        return {(value / step).to_integral_value(ROUND_HALF_UP) * step for value in values}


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


def _precision(number: str, multiplier: Decimal | None) -> Decimal | None:
    whole, _, decimals = number.replace(",", "").partition(".")
    significant = (whole + decimals if decimals else whole.rstrip("0")).lstrip("0")
    if multiplier is None or len(significant) < 2:
        return None
    return multiplier.scaleb(-len(decimals))


def _is_aside(text: str, start: int, end: int) -> bool:
    """Is the bracket from ``start`` to ``end`` part of a sentence that names no loss?

    "Cue Pty Ltd (15%), which" is. A table cell, "Net margin (5.0%) 4.2%", and "revenue fell
    (17%), while" are not. A sentence may run over a line break, but not over a blank line.
    """
    after = _TEXT_AFTER.match(text, end)
    line_start = text.rfind("\n", 0, start) + 1
    if not after or not _WORD_BEFORE.search(text[line_start:start]):
        return False
    sentence_start = max((m.end() for m in _SENTENCE_BREAK.finditer(text, 0, start)), default=0)
    return not LOSS_WORDS.search(text, sentence_start, after.end())


def names_cents_unit(text: str) -> bool:
    """Does the text name a cents unit (cents, cps, cpu or the cent sign)?"""
    return bool(_CENTS_UNIT.search(text))


def extract_figures(text: str) -> list[Figure]:
    """Every figure in the text, as written and in canonical form, in order."""
    cleaned = _NOT_FIGURES.sub(_blank, text)
    after_currency = {
        mark.end()
        for pattern in (_CURRENCY_BEFORE, _CURRENCY_RANGE_BEFORE)
        for mark in pattern.finditer(cleaned)
    }
    figures: list[Figure] = []
    for match in _FIGURE.finditer(cleaned):
        number = match.group("num")
        cps = bool(match.group("cps"))
        currency = bool(match.group("cur1") or match.group("cur2"))
        scale_text = match.group("scale") or (None if cps else match.group("scale2"))
        scale_end = match.end("scale") if match.group("scale") else match.end("scale2")
        cents = match.group("cents")
        percent = match.group("pct")
        # Accounting style only: the bracket must hold just the number, "(3.4)". A bracket that
        # starts with a currency mark or a word is an aside, "(XOF 14.25 billion)".
        brackets = bool(match.group("open") and match.group("close") and not match.group("cur2"))
        if cps and currency:  # "in AUD (14.0 cps)" is an aside too
            brackets = False
        negative = bool(match.group("neg")) or brackets
        marked = bool(currency or scale_text or cents or percent)
        # With cps, only a minus sign makes the plain number negative: "14.0 cps (13.0 cps)".
        minus = bool(match.group("neg")) or (brackets and not cps)
        has_plain = cps and not currency or not marked
        if (
            has_plain
            and not minus
            and re.fullmatch(r"\d{4}", number)
            and _MIN_YEAR <= int(number) <= _MAX_YEAR
        ):
            continue
        value = written = Decimal(number.replace(",", ""))
        multiplier, other = _scale_of(cleaned, scale_text, scale_end, currency)
        others: list[Decimal] = []
        if multiplier:
            value *= multiplier
        elif cents and not currency:
            value /= _HUNDRED
        if other is not None:
            others.append(written * other)
        unmarked = not (scale_text or cents or percent)
        below = match.group("below") or match.group("below2")
        # Only an amount as it stands may skip a note mark, not "($860) 13" or "$(860 13".
        if (
            currency
            and not match.group("close")
            and (match.group("cur2") or not match.group("open"))
        ):
            note = _NOTE_THEN_SCALE.match(cleaned, match.end())
            below = below or (note.group("scale") if note else None)
        if below and unmarked:
            others.append(written * _SCALES[below.strip().lower()])
        sign = -1 if negative else 1
        if (
            percent
            and brackets
            and not match.group("neg")
            and not below
            and _is_aside(text, match.start("open"), match.end())
        ):
            others.append(-written)  # the sign below makes it positive
        # A scale word on the next line may belong to that line, so the number may still be bare.
        unscaled = unmarked and (
            bool(match.group("below")) or not _NOT_BARE_AFTER.match(cleaned, match.end())
        )
        figures.append(
            Figure(
                match.group(0).strip(),
                _canonical(value * sign),
                match.start("num"),
                tuple(_canonical(o * sign) for o in others),
                in_cents=bool(cents) and not currency,
                bracketed=brackets and not match.group("neg"),
                unscaled=unscaled,
                bare=unscaled and not currency and match.start() not in after_currency,
                plain=_canonical(-written if minus else written) if has_plain else None,
                money=bool(currency or multiplier) and not (cents or percent),
                precision=_precision(number, multiplier),
            )
        )
    return figures


def extract_numbers(text: str) -> list[Decimal]:
    """Every figure in the text in canonical form, in order."""
    return [figure.value for figure in extract_figures(text)]
