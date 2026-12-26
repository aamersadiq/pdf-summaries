from typing import Any

import pytest

from pdfsum.checks.checks import CheckResult, check_format
from pdfsum.summarise.schema import KeyFigure, Section, Summary

LONG_DOC_PAGES = 20


def _summary(**overrides: Any) -> Summary:
    data: dict[str, Any] = {
        "headline": "XYZ raises $25m via placement at $0.42",
        "announcement_type": "capital_raising",
        "key_points": ["a", "b", "c"],
        "key_figures": [KeyFigure(label="Amount raised", value="$25.0m", page=1)],
        "sections": [],
        "is_scanned_or_unreadable": False,
    }
    data.update(overrides)
    return Summary(**data)


def _sections(n: int, points: int = 2) -> list[Section]:
    return [Section(title=f"S{i}", points=["p"] * points) for i in range(n)]


TEXTS = ["XYZ Limited raises $25m via a placement at $0.42 per share."]
SCAN = [""]


def _check(summary: Summary, n_pages: int = 5, texts: list[str] | None = None) -> CheckResult:
    return check_format(summary, n_pages, LONG_DOC_PAGES, TEXTS if texts is None else texts)


def test_short_example_passes() -> None:
    result = _check(_summary())
    assert result.name == "format"
    assert result.status == "pass"
    assert result.details["problems"] == []


def test_long_doc_with_valid_sections_passes() -> None:
    assert _check(_summary(sections=_sections(3)), n_pages=50).status == "pass"


@pytest.mark.parametrize(
    ("overrides", "n_pages", "fragment"),
    [
        ({"key_points": ["a", "b"]}, 5, "key points"),
        ({"key_points": ["p"] * 7}, 5, "key points"),
        ({"headline": "x" * 121}, 5, "headline"),
        ({"headline": "   "}, 5, "headline"),
        ({"sections": _sections(3)}, 5, "section"),
        ({"sections": _sections(2)}, 50, "section"),
        ({"sections": _sections(8)}, 50, "section"),
        ({"sections": _sections(3, points=6)}, 50, "points"),
        ({"sections": _sections(3, points=1)}, 50, "points"),
        ({"key_figures": [KeyFigure(label="a", value="1", page=0)]}, 5, "page"),
        ({"key_figures": [KeyFigure(label="a", value="1", page=6)]}, 5, "page"),
        (
            {"key_figures": [KeyFigure(label="a", value="1", page=1)] * 7},
            5,
            "key figures",
        ),
    ],
)
def test_failures_are_listed(overrides: dict[str, Any], n_pages: int, fragment: str) -> None:
    result = _check(_summary(**overrides), n_pages)
    assert result.status == "fail"
    problems = result.details["problems"]
    assert problems
    assert any(fragment in p for p in problems)
    assert all(isinstance(p, str) for p in problems)


def test_headline_of_120_chars_and_boundary_counts_pass() -> None:
    summary = _summary(
        headline="x" * 120,
        key_points=["p"] * 6,
        key_figures=[KeyFigure(label="a", value="1", page=5)] * 6,
    )
    assert _check(summary, n_pages=5).status == "pass"


def test_long_doc_boundary_is_short() -> None:
    assert _check(_summary(), n_pages=20).status == "pass"
    assert _check(_summary(sections=_sections(3)), n_pages=20).status == "fail"


def test_each_problem_listed() -> None:
    result = _check(_summary(key_points=["a"], headline="x" * 200))
    assert len(result.details["problems"]) == 2


def test_unreadable_with_everything_empty_passes() -> None:
    summary = _summary(is_scanned_or_unreadable=True, key_points=[], key_figures=[], sections=[])
    assert _check(summary, texts=SCAN).status == "pass"


def test_unreadable_fails_when_the_pdf_has_text() -> None:
    summary = _summary(is_scanned_or_unreadable=True, key_points=[], key_figures=[], sections=[])
    [problem] = _check(summary).details["problems"]
    assert "marked scanned or unreadable" in problem and "has text" in problem


@pytest.mark.parametrize(
    "overrides",
    [
        {"key_points": ["a", "b", "c"]},
        {"key_figures": [KeyFigure(label="a", value="1", page=1)]},
        {"sections": _sections(3)},
    ],
)
def test_unreadable_with_content_fails(overrides: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "is_scanned_or_unreadable": True,
        "key_points": [],
        "key_figures": [],
        "sections": [],
    }
    base.update(overrides)
    result = _check(_summary(**base), texts=SCAN)
    assert result.status == "fail"
    assert result.details["problems"]
