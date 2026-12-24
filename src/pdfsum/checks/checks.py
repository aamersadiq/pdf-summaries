"""Automatic checks on a summary. Each returns a `CheckResult`."""

from typing import Any, Literal, NamedTuple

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


def check_format(summary: Summary, n_pages: int, long_doc_pages: int) -> CheckResult:
    """Check the agreed shape of a summary. `details["problems"]` is empty on pass."""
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
        if summary.key_points or summary.key_figures or summary.sections:
            problems.append(
                "The document is marked scanned or unreadable, so key points, "
                "key figures and sections must all be empty."
            )
    else:
        _check_key_points(summary, problems)
        _check_key_figures(summary, n_pages, problems)
        _check_sections(summary, n_pages, long_doc_pages, problems)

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
