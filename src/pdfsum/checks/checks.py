"""Automatic checks on a summary. Each returns a `CheckResult`."""

import re
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pdfsum.checks.markup import foreign_markup
from pdfsum.checks.numbers import (
    LOSS_WORDS,
    Figure,
    extract_figures,
    is_about_length,
    names_cents_unit,
)
from pdfsum.checks.table_units import table_values
from pdfsum.config import Settings
from pdfsum.pdf.tools import has_text_layer
from pdfsum.summarise.schema import Summary

MAX_HEADLINE_CHARS = 120
MIN_KEY_POINTS = 3
MAX_KEY_POINTS = 6
MAX_KEY_FIGURES = 6
MIN_SECTIONS = 3
MAX_SECTIONS = 7
MIN_SECTION_POINTS = 2
MAX_SECTION_POINTS = 5


class CheckResult(NamedTuple):
    name: Literal["format", "numbers", "tone"]
    status: Literal["pass", "fail", "unverifiable"]
    details: dict[str, Any]


def check_format(
    summary: Summary, n_pages: int, long_doc_pages: int, texts: list[str]
) -> CheckResult:
    """Check the agreed shape of a summary. `details["problems"]` is empty on pass.

    ``texts`` is the PDF's text per page. A PDF that has text is not unreadable, and a web
    address, a link or an HTML tag must be in that text.
    """
    problems: list[str] = []

    headline_length = len(summary.headline)
    if not summary.headline.strip():
        problems.append("The headline is empty.")
    elif headline_length > MAX_HEADLINE_CHARS:
        problems.append(
            f"The headline is {headline_length} characters; the most allowed is "
            f"{MAX_HEADLINE_CHARS}."
        )

    if summary.is_scanned_or_unreadable:
        if has_text_layer(texts):
            problems.append(
                "The document is marked scanned or unreadable, but the PDF has text that can be "
                "read."
            )
        if summary.key_points or summary.key_figures or summary.sections:
            problems.append(
                "The document is marked scanned or unreadable, so key points, "
                "key figures and sections must all be empty."
            )
    else:
        _check_key_points(summary, problems)
        _check_key_figures(summary, n_pages, problems)
        _check_sections(summary, n_pages, long_doc_pages, problems)
    _check_markup(summary, texts, problems)

    return CheckResult("format", "fail" if problems else "pass", {"problems": problems})


def _check_key_points(summary: Summary, problems: list[str]) -> None:
    count = len(summary.key_points)
    if not MIN_KEY_POINTS <= count <= MAX_KEY_POINTS:
        problems.append(
            f"There are {count} key points; there must be {MIN_KEY_POINTS} to {MAX_KEY_POINTS}."
        )


def _check_key_figures(summary: Summary, n_pages: int, problems: list[str]) -> None:
    if len(summary.key_figures) > MAX_KEY_FIGURES:
        problems.append(
            f"There are {len(summary.key_figures)} key figures; the most allowed is "
            f"{MAX_KEY_FIGURES}."
        )
    for figure in summary.key_figures:
        if not 1 <= figure.page <= n_pages:
            problems.append(
                f"Key figure '{figure.label}' cites page {figure.page}, but the document "
                f"has pages 1 to {n_pages}."
            )


def _check_sections(
    summary: Summary, n_pages: int, long_doc_pages: int, problems: list[str]
) -> None:
    count = len(summary.sections)
    if n_pages <= long_doc_pages:
        if count:
            problems.append(
                f"A document of {n_pages} pages must have no sections, but it has {count}."
            )
        return
    if not MIN_SECTIONS <= count <= MAX_SECTIONS:
        problems.append(
            f"There are {count} sections; a document of {n_pages} pages needs "
            f"{MIN_SECTIONS} to {MAX_SECTIONS}."
        )
    for section in summary.sections:
        points = len(section.points)
        if not MIN_SECTION_POINTS <= points <= MAX_SECTION_POINTS:
            problems.append(
                f"Section '{section.title}' has {points} points; it needs "
                f"{MIN_SECTION_POINTS} to {MAX_SECTION_POINTS}."
            )


def _check_markup(summary: Summary, texts: list[str], problems: list[str]) -> None:
    written = [*_summary_texts(summary), *(figure.value for figure in summary.key_figures)]
    if found := foreign_markup(written, "\n".join(texts)):
        problems.append(
            "The summary has a web address, a link or an HTML tag that the PDF's text does not "
            f"have: {', '.join(found)}."
        )


_SENTENCE_END = re.compile(r"[.!?;](?=\s|$)|\n")


class _SourceValues(NamedTuple):
    """The figures of one page, or of several."""

    values: set[Decimal]
    """Every reading of every figure, `Figure.other` included."""
    cps: set[Decimal]
    """Figures written with cps, cpu or the cent sign, as they stand: 14 for "14.0 cps"."""
    bare_cents: set[Decimal]
    """Numbers without any mark, from pages that name a cents unit: "Dividend (cents) 14.0"."""
    in_table_unit: set[Decimal]
    """Numbers times the money unit of their row or heading: 18,529,000 for "($000s) 18,529"."""
    metres: set[Decimal]
    """Numbers written with an "m" that may mean metres: 850 for "850m downhole"."""

    def readings(self, figure: Figure, whole: str = "") -> list[tuple[Decimal, set[Decimal]]]:
        """The values a summary's figure may have, each with the source values to look in.

        ``whole`` is the value of a key figure: "($3.3m)" is a loss there and an aside in prose.
        """
        found_as = [(figure.value, self.values)]
        if figure.plain is not None:
            found_as += [(figure.plain, self.values), (figure.plain, self.cps)]
        if figure.in_cents:
            found_as.append((figure.value * 100, self.bare_cents))
            if figure.bracketed:  # "14.0 cents (13.0 cents)": last period's, or a loss
                found_as += [(-value, pool) for value, pool in found_as]
        if figure.money:
            found_as.append((figure.value, figure.rounded(self.in_table_unit)))
        if figure.bracketed_amount and (figure.scale_after_bracket or figure.text == whole.strip()):
            found_as += [(-value, pool) for value, pool in found_as]
        return found_as


def _page_values(text: str) -> _SourceValues:
    figures = extract_figures(text)
    values: set[Decimal] = set()
    for figure in figures:
        values.add(figure.value)
        values.update(figure.other)
    return _SourceValues(
        values,
        {figure.plain for figure in figures if figure.in_cents and figure.plain is not None},
        {figure.value for figure in figures if figure.bare} if names_cents_unit(text) else set(),
        table_values(text, figures),
        {figure.metres for figure in figures if figure.metres is not None},
    )


def _join(pages: Sequence[_SourceValues]) -> _SourceValues:
    return _SourceValues(
        set().union(*(page.values for page in pages)),
        set().union(*(page.cps for page in pages)),
        set().union(*(page.bare_cents for page in pages)),
        set().union(*(page.in_table_unit for page in pages)),
        set().union(*(page.metres for page in pages)),
    )


def _date_words(written: str) -> re.Pattern[str]:
    """A date or period as whole words, and never as part of a longer number or an amount."""
    words = r"\s+".join(re.escape(part) for part in written.split())
    return re.compile(rf"(?<![\w$€£])(?<!\d[.,]){words}(?!\w)(?![.,]\d)", re.IGNORECASE)


def figures_not_in_source(
    figures: list[str], texts: list[str], sentences: Sequence[str] = ()
) -> list[str]:
    """The ``figures``, and the numbers in ``sentences``, that no page has: each once.

    A looser match than ``check_numbers``, for a person to look into: units, currencies and
    signs are ignored. A figure that holds no number to compare (a date, a period such as
    ``Q3 FY29``) is looked for as words.
    """
    source = _join([_page_values(text) for text in texts])
    everything = "\n".join(texts)
    missing: list[str] = []
    for written, is_figure in [(f, True) for f in figures] + [(s, False) for s in sentences]:
        found = extract_figures(written)
        missing += [
            figure.text
            for figure in found
            if not any(value in pool or -value in pool for value, pool in source.readings(figure))
        ]
        if is_figure and not found and not _date_words(written).search(everything):
            missing.append(written)
    return list(dict.fromkeys(missing))


def _sentence_at(text: str, position: int) -> str:
    start = 0
    for end in _SENTENCE_END.finditer(text):
        if end.end() > position:
            return text[start : end.end()]
        start = end.end()
    return text[start:]


def _is_found(figure: Figure, context: str, source: _SourceValues, whole: str = "") -> bool:
    """Is the figure in the source?

    A positive figure also matches a source figure that is negative (a loss written as
    "(3.4m)"), but only when the same sentence says it is a loss or a decline. "850m" also
    matches metres, but only when the sentence is about a length.
    """
    readings = source.readings(figure, whole)
    if any(value in pool for value, pool in readings):
        return True
    if figure.length_may_end and figure.metres in source.metres and is_about_length(context):
        return True
    if any(value > 0 and -value in pool for value, pool in readings):
        return bool(LOSS_WORDS.search(context))
    return False


def check_numbers(summary: Summary, texts: list[str]) -> CheckResult:
    """Every figure in the summary must be in the source.

    Headline, key points, sections and the label of a key figure: anywhere in the document. The
    value of a key figure: on its page or the page either side. `details["missing"]`
    lists what was not found.
    """
    if not has_text_layer(texts):
        return CheckResult("numbers", "unverifiable", {"missing": []})

    per_page = [_page_values(text) for text in texts]
    anywhere = _join(per_page)
    missing: list[dict[str, Any]] = []

    def _look_in_document(text: str, where: str) -> None:
        for figure in extract_figures(text):
            if not _is_found(figure, _sentence_at(text, figure.start), anywhere):
                missing.append({"text": figure.text, "where": where})

    _look_in_document(summary.headline, "headline")
    for point in summary.key_points:
        _look_in_document(point, "key_point")
    for section in summary.sections:
        _look_in_document(section.title, "section")
        for point in section.points:
            _look_in_document(point, "section")
    for key_figure in summary.key_figures:
        # Pages are 1-based: page p is texts[p - 1], so the pages either side are p - 2 .. p.
        nearby = _join(per_page[max(key_figure.page - 2, 0) : max(key_figure.page + 1, 0)])
        context = f"{key_figure.label}. {key_figure.value}"
        for figure in extract_figures(key_figure.label):
            if not _is_found(figure, context, anywhere):
                missing.append({"text": figure.text, "where": "key_figure_label"})
        for figure in extract_figures(key_figure.value):
            if not _is_found(figure, context, nearby, key_figure.value):
                missing.append(
                    {"text": figure.text, "where": "key_figure", "page": key_figure.page}
                )

    return CheckResult("numbers", "fail" if missing else "pass", {"missing": missing})


def load_denylist(path: Path) -> list[str]:
    """Read the tone denylist: one word or phrase per line, lower-cased.

    A line starting with `!` is an allowed phrase and keeps its `!`. Blank lines and lines
    starting with `#` are ignored. Raises ``ValueError`` for a `!` without a phrase.
    """
    entries: list[str] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        entry = line.strip().lower()
        if not entry or entry.startswith("#"):
            continue
        if entry.startswith(_ALLOWED):
            phrase = entry.removeprefix(_ALLOWED).strip()
            if not re.search(r"\w", phrase):
                raise ValueError(f"{path}, line {number}: a phrase must follow the {_ALLOWED}")
            entry = _ALLOWED + phrase
        entries.append(entry)
    return entries


# Starts a denylist line that names an allowed phrase.
_ALLOWED = "!"
# Stands where an allowed phrase was, so the words around it do not join up into an entry.
_TAKEN_OUT = "\0"


# Between two words of a phrase. The second may stand in quotation marks: a "buy" rating.
_QUOTES = "[\"'\u2018\u2019\u201c\u201d]*"
_PHRASE_GAP = rf"{_QUOTES}\s+{_QUOTES}"
# A hyphen that joins on another word, also one that a PDF's line ends with.
_JOINED_ON = r"[-\u2010\u2011](?:[ \t]*\r?\n[ \t]*)?\w"


def _whole_phrase(entry: str) -> re.Pattern[str]:
    """Match the entry only as a whole word or phrase, ignoring case.

    "strong" does not match "strongly", and "strong buy" matches only as that phrase. A phrase
    does not match when a hyphen joins its last word to another: "a buy" is not in "a buy-back".
    A one-word entry does: "strong" is in "strong-performing".
    """
    parts = [re.escape(part) for part in entry.split()]
    end = rf"(?!\w|{_JOINED_ON})" if len(parts) > 1 else r"(?!\w)"
    return re.compile(rf"(?<!\w){_PHRASE_GAP.join(parts)}{end}", re.IGNORECASE)


def _summary_texts(summary: Summary) -> list[str]:
    texts = [summary.headline, *summary.key_points]
    texts.extend(figure.label for figure in summary.key_figures)
    for section in summary.sections:
        texts.append(section.title)
        texts.extend(section.points)
    return texts


def check_tone(summary: Summary, source_text: str, denylist: list[str]) -> CheckResult:
    """No advice or opinion words, unless the source uses the same word itself.

    The allowed phrases (`!`) are first taken out of the summary and of the source: a source
    with "a buy now, pay later product" does not make "a buy" the source's own word.
    `details["words"]` lists the flagged entries once each, sorted, in lower case.
    """
    allowed = [
        _whole_phrase(entry.removeprefix(_ALLOWED))
        for entry in denylist
        if entry.startswith(_ALLOWED)
    ]

    def without_allowed(text: str) -> str:
        for phrase in allowed:
            text = phrase.sub(_TAKEN_OUT, text)
        return text

    texts = [without_allowed(text) for text in _summary_texts(summary)]
    source_text = without_allowed(source_text)
    flagged: set[str] = set()
    for entry in denylist:
        if entry.startswith(_ALLOWED):
            continue
        pattern = _whole_phrase(entry)
        if any(pattern.search(text) for text in texts) and not pattern.search(source_text):
            flagged.add(entry.lower())
    words = sorted(flagged)
    return CheckResult("tone", "fail" if words else "pass", {"words": words})


def run_checks(
    summary: Summary,
    n_pages: int,
    texts: list[str],
    settings: Settings,
    denylist: list[str] | None = None,
) -> list[CheckResult]:
    """Run format, numbers and tone, in that order.

    Pass ``denylist`` (the worker loads it once at start). With ``None``, the file named in
    settings is read on every call.
    """
    if denylist is None:
        denylist = load_denylist(settings.tone_denylist_file)
    return [
        check_format(summary, n_pages, settings.long_doc_pages, texts),
        check_numbers(summary, texts),
        check_tone(summary, "\n".join(texts), denylist),
    ]


def describe(result: CheckResult) -> str | None:
    """What a check found, in words for the reviewer (the score's comment). None on a pass."""
    if result.status == "unverifiable":
        return "The PDF has no text to check the numbers against."
    if result.status == "pass":
        return None
    if result.name == "numbers":
        figures = ", ".join(f"{m['text']} ({m['where']})" for m in result.details["missing"])
        return f"Not found in the PDF: {figures}"
    if result.name == "tone":
        words = ", ".join(result.details["words"])
        return f"Advice or opinion words that the PDF does not use: {words}"
    return " ".join(result.details["problems"])


def needs_review(results: list[CheckResult]) -> bool:
    """A summary is held for review only if some check failed."""
    return any(result.status == "fail" for result in results)
