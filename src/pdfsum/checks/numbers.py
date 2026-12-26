"""Find the figures in a piece of text and give each one a canonical value.

Two spellings of the same figure get the same `Decimal`: `$25m`, `A$25.0 million` and
`25,000,000` are all 25000000; `14.0 cps`, `14 cents` and `$0.14` are all 0.14. Years,
dates and period labels are not figures and are skipped. Numbers written as words ("six")
are not found.
"""

import re
from bisect import bisect_left, bisect_right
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
_EXACT_DIGITS = 28  # what Python's decimal arithmetic keeps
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
      | (?P<cents>c\b|\s?cents?\b|(?P<cps>\s?(?:cps|cpu)\b|\s?¢(?!\w)))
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
# After a number, a scale word at the start of the next line: "203.7 \nmillion". Never a single
# letter, and never across a blank line. In "$860 13\nmillion" the 13 is a note mark.
_SCALE_BELOW = re.compile(
    rf"(?P<note>[ \t]+\d{{1,2}})?[ \t]*\n[ \t]*(?P<word>{_SCALE_WORDS})\b(?P<close>\s*\))?",
    re.IGNORECASE,
)

# Words that say a figure is a loss, a decline or money paid out. "Used" alone is not one.
LOSS_WORDS = re.compile(
    r"\b(?:loss(?:es)?|deficits?|decreas\w*|declin\w*|fell|fall(?:s|en|ing)?|down|negative"
    r"|outflows?|lower|cash\s+used\s+(?:in|for)"
    r"|used\s+in\s+(?:operating|investing|financing)\s+activities)\b",
    re.IGNORECASE,
)
# A percentage in brackets that is an ownership share: "Cue Pty Ltd (15%)." or "(\u201cEBRD\u201d)
# (17.5%), which". A company's legal suffix, or a defined name, stands before it on its line. SA, NV
# and SE without points are left out: they are also places. What follows is running text, and not
# what a table cell may hold, "n/a" or "bp".
_LEGAL_SUFFIX = (
    r"(?:Ltd|LTD|Limited|LIMITED|Inc|INC|LLC|L\.?P|LLP|plc|Plc|PLC|Corp|CORP|Corporation"
    r"|CORPORATION|NL|N\.L|GmbH|GMBH|AG|S\.A|N\.V|B\.?V|S\.p\.A|S\.?[aA]\.?[rR]\.?[lL])"
)
_DEFINED_NAME = r"\([\"\u201c][A-Z][^\"\u201c\u201d()\n]{0,60}[\"\u201d]\)"
_TABLE_WORDS = r"(?:n[/.]?[am]|nmf|pp|ppts?|pts?|points|bps?|basis|cps|x|vs|to|flat|compared)\b"
_SHARE = re.compile(
    rf"(?:(?<!\w){_LEGAL_SUFFIX}\.?|{_DEFINED_NAME})[ \t]*(?P<open>\()[^()\n]{{1,20}}\)"
    rf"(?:[,.;]|[ \t]+(?!{_TABLE_WORDS})[a-z]+\b)"
)
_LOSS_WORD_NEXT = re.compile(rf"\)[,;]?\s+{LOSS_WORDS.pattern}", re.IGNORECASE)
# A sentence ends only where that is certain, because a loss word anywhere in it counts.
_BLANK_LINE = re.compile(r"\n[^\S\n]*\n")
_FULL_STOP = re.compile(r"[.!?]\s+(?=[A-Z])")
_ABBREVIATION = re.compile(
    rf"(?:^|[\W_])(?:{_LEGAL_SUFFIX}|approx|vs|No|Nos|Pty|Pte|Co|St|Mt|Mr|Mrs|Ms|Dr|incl|excl|est"
    r"|[A-Z])\Z",
    re.IGNORECASE,
)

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
# A summary's bare "15m" is a length only where nothing else is likely (`is_about_length`): the text
# has one of these words, names no money and nothing counted or weighed, and after the "m" comes the
# end, a mark or a word that goes with a length. A hyphen or slash may join on a unit: "15m-tonne".
_LENGTH_WORD = re.compile(
    r"\b(?:downhole|(?<!in-)depths?|lengths?|thickness|widths?)\b", re.IGNORECASE
)
_AFTER_LENGTH = re.compile(
    r"\s*(?:\Z|(?![-/]\w)[^\w\s]|[-\u2013]\d"
    r"|(?:downhole|deep|long|thick|wide|at|below|above|from|to|in\s+(?:depth|length))\b)",
    re.IGNORECASE,
)
_MONEY_WORD = re.compile(
    rf"{_CURRENCY}|[\u00a5\u20b9\u20a9]|\b(?:dollars?|euros?|pounds?|yen|yuan|rupees?|rs|cents?"
    r"|cash|money|revenues?|sales|income|earnings|EBIT\w*|NPAT|profit\w*|loss(?:es)?|margins?"
    r"|cost\w*|expens\w*|expenditure|spen[dt]\w*|capex|opex|budget\w*|rais(?:e[sd]?|ing)|fund\w*"
    r"|financ\w*|capital\w*|market\s+cap|placement|proceeds|debts?|loans?|facility|facilities"
    r"|invest\w*|pric\w*|valu\w*|worth|paid|pay\w*|dividends?|discount\w*|fees?|royalt\w*|tax\w*"
    r"|assets|equity|warrants?|grant\w*|contract\w*|bonds?|leave|provision\w*)\b",
    re.IGNORECASE,
)
# "Meters" are devices. "Metres" is no length word either: it is part of "cubic metres".
_COUNTED = re.compile(
    r"\b(?:tonn(?:es?|age)|(?<!/)k?t|mt|ounces?|m?oz|barrels?|m*bbls?|bcf|m*boe|kg|litres?|shares?"
    r"|shareholders?|CDIs?|options?|units?|security|securities|customers?|subscribers?"
    r"|passengers?|people|users?|cubic|square|bcm|resources?|reserves?|[mk]?lbs?|[gpt]j|[mg]l"
    r"|gallons?|meters?)\b",
    re.IGNORECASE,
)


class Figure(NamedTuple):
    text: str  # as written
    value: Decimal  # canonical
    start: int  # where it starts in the text
    # Other readings, used on the source side only: "m" may be metres or millions, the scale word
    # may be on the next line, and "Cue Pty Ltd (15%)" is a share, not a loss.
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
    # A currency amount alone in its brackets: "($3.3m)", or "($3.3) million" with the scale after
    # them. In a summary it may be a loss (`_SourceValues.readings`).
    bracketed_amount: bool = False
    scale_after_bracket: bool = False
    # The number of a lower-case "m" with no currency, read as metres: 850 for "850m". In a
    # summary it counts only if what follows allows a length, and in a text `is_about_length`.
    metres: Decimal | None = None
    length_may_end: bool = False

    def rounded(self, values: set[Decimal]) -> set[Decimal]:
        """The ``values``, rounded half up as this figure is written, if it may be rounded."""
        step = self.precision
        if step is None:
            return values
        return {(value / step).to_integral_value(ROUND_HALF_UP) * step for value in values}


def _canonical(value: Decimal) -> Decimal:
    value = value.normalize()
    if value == value.to_integral_value() and value.adjusted() < _EXACT_DIGITS:
        return value.quantize(Decimal(1))
    return value  # longer numbers cannot be written out: they stay 1.2E+30, which compares equal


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


def _ownership_shares(text: str) -> set[int]:
    """Where the brackets of the ownership shares start, in sentences that name no loss."""
    shares = list(_SHARE.finditer(text))
    if not shares:
        return set()
    ends = [0, *(line.end() for line in _BLANK_LINE.finditer(text))]
    ends += [
        stop.end()
        for stop in _FULL_STOP.finditer(text)
        if not _ABBREVIATION.search(text[max(0, stop.start() - 15) : stop.start()])
    ]
    ends.sort()
    losses = [loss.start() for loss in LOSS_WORDS.finditer(text)]
    found: set[int] = set()
    for share in shares:
        start = share.start("open")
        sentence = ends[bisect_right(ends, start) - 1]
        loss_before = bisect_left(losses, sentence) < bisect_left(losses, start)
        if not loss_before and not _LOSS_WORD_NEXT.match(text, text.index(")", start)):
            found.add(start)
    return found


def _scale_below(text: str, figure: re.Match[str]) -> Decimal | None:
    """The multiplier of a scale word on the line below an unmarked figure, with its sign.

    It is looked for in the text itself, where a date or a period is not blanked out.
    """
    below = _SCALE_BELOW.match(text, figure.end())
    if not below:
        return None
    accounting = bool(figure["open"]) and not figure["cur2"]
    if below["note"] and (figure["close"] or accounting or not (figure["cur1"] or figure["cur2"])):
        return None  # only an amount as it stands may skip a note mark, not "$(860) 13"
    negative = figure["neg"] or (accounting and (figure["close"] or below["close"]))
    return _SCALES[below["word"].lower()] * (-1 if negative else 1)


def is_about_length(text: str) -> bool:
    """Does the text name a length, and no money and nothing counted? When in doubt, no."""
    return bool(_LENGTH_WORD.search(text)) and not (
        _MONEY_WORD.search(text) or _COUNTED.search(text)
    )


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
    shares = _ownership_shares(text)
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
        sign = -1 if negative else 1
        readings = [_canonical(o * sign) for o in others]
        if percent and brackets and match.start("open") in shares:
            readings.append(_canonical(written))
        unmarked = not (scale_text or cents or percent)
        scale_below = _scale_below(text, match) if unmarked else None
        if scale_below is not None:
            readings.append(_canonical(written * scale_below))
        no_currency = not currency and match.start() not in after_currency
        metres = no_currency and (match.group("scale") or "").strip() == "m"
        unscaled = unmarked and not _NOT_BARE_AFTER.match(cleaned, match.end())
        figures.append(
            Figure(
                match.group(0).strip(),
                _canonical(value * sign),
                match.start("num"),
                tuple(readings),
                in_cents=bool(cents) and not currency,
                bracketed=brackets and not match.group("neg"),
                unscaled=unscaled,
                bare=unscaled and no_currency,
                plain=_canonical(-written if minus else written) if has_plain else None,
                money=bool(currency or multiplier) and not (cents or percent),
                precision=_precision(number, multiplier),
                bracketed_amount=bool(
                    match.group("open") and match.group("cur2") and match.group("close")
                )
                and not (match.group("neg") or cents or percent),
                scale_after_bracket=bool(match.group("scale2")) and not match.group("scale"),
                metres=_canonical(written * sign) if metres else None,
                length_may_end=metres and bool(_AFTER_LENGTH.match(text, match.end("scale"))),
            )
        )
    return figures


def extract_numbers(text: str) -> list[Decimal]:
    """Every figure in the text in canonical form, in order."""
    return [figure.value for figure in extract_figures(text)]
