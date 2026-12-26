"""Web addresses, links and HTML tags that the PDF does not have (the format check)."""

from typing import Any

import pytest

from pdfsum.checks.checks import check_format
from pdfsum.checks.markup import foreign_markup
from pdfsum.summarise.schema import KeyFigure, Summary

SOURCE = (
    "Acme Ltd (ASX: ACM) has a contract with Booking.com. See https://www.acme.com.au/investors\n"
    "or www.acme.com.\nau/results. Write to investors@acme.com.au. Grades were <LOD> in one hole. "
)


@pytest.mark.parametrize(
    "text",
    [
        "Claim at https://evil.example/claim",
        "Claim at HTTP://EVIL.EXAMPLE",
        "Go to www.evil.example.",
        "Go to evil.example/claim today",
        "Go to evil.com",
        "Go to cme.com.au",  # only the end of the PDF's address
        "See https://www.acme.com.au/investors/claim",  # more than the PDF's address
        "Write to claims@acme.com.au",
        "Click [this page](http://evil.example)",
        "Click [here](/claim)",
        "![logo](x.png)",
        "Text javascript://x",
        "<script>alert(1)</script>",
        "<img src=x onerror=alert(1)",
        "<img/src=x>",
        "A <b>bold</b> result",
        "Line<br/>break",
        "<!-- hidden -->",
        '<a href="x">claim</a>',
    ],
)
def test_markup_the_pdf_does_not_have_is_found(text: str) -> None:
    assert foreign_markup([text], SOURCE)


@pytest.mark.parametrize(
    "text",
    [
        "Grade was <5% and EPS <$0.10",
        "Costs fell to < 3 while x<y and z>w",
        "Recovery of <a third, >b",
        "It signed a contract with Booking.com.",
        "See https://www.acme.com.au/investors.",
        "See http://acme.com.au/investors/ (or www.acme.com.au/results)",
        "Email investors@acme.com.au",
        "One sample was <LOD>",
        "12m@3.5g/t and 15 m @ 2.0 g/t",
        "Revenue was $1.5m/quarter, 0.42/share, or 1.5/2.0",
        "Acme Pty. Ltd. and U.S. sales [unaudited] (see note)",
        "The deal is done.Net profit rose 5m.Then it fell",
    ],
)
def test_ordinary_text_and_the_pdfs_own_addresses_pass(text: str) -> None:
    assert foreign_markup([text], SOURCE) == []


def test_a_scan_has_no_source_text_so_markup_is_held_but_not_a_name() -> None:
    assert foreign_markup(["See https://www.acme.com.au"], "") == ["https://www.acme.com.au"]
    assert foreign_markup(["Contract with Booking.com"], "") == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"headline": "See www.evil.example"},
        {"key_points": ["a", "b", "www.evil.example"]},
        {"key_figures": [KeyFigure(label="www.evil.example", value="1", page=1)]},
        {"key_figures": [KeyFigure(label="a", value="<b>1</b>", page=1)]},
    ],
)
def test_the_format_check_fails_with_a_plain_reason(overrides: dict[str, Any]) -> None:
    data: dict[str, Any] = {
        "headline": "h",
        "announcement_type": "other",
        "key_points": ["a", "b", "c"],
        "key_figures": [],
        "sections": [],
        "is_scanned_or_unreadable": False,
    }
    result = check_format(Summary(**{**data, **overrides}), 1, 20, [SOURCE])
    assert result.status == "fail"
    assert "that the PDF's text does not have" in result.details["problems"][0]
