from decimal import Decimal
from typing import Any

import pytest

from pdfsum.checks.checks import check_numbers
from pdfsum.checks.numbers import extract_numbers
from pdfsum.summarise.schema import KeyFigure, Section, Summary

TEXT = "This page has plenty of readable text, enough to count as a text layer for the check."


def D(value: str) -> Decimal:
    return Decimal(value)


# --- normalisation: one test per brief table row ---------------------------------------


@pytest.mark.parametrize("text", ["$25m", "$25.0m", "A$25 million", "25,000,000"])
def test_twenty_five_million_forms(text: str) -> None:
    assert extract_numbers(text) == [D("25000000")]


@pytest.mark.parametrize("text", ["$1.2bn", "$1.2 billion", "1,200 million"])
def test_one_point_two_billion_forms(text: str) -> None:
    assert extract_numbers(text) == [D("1200000000")]


@pytest.mark.parametrize("text", ["12%", "12 per cent", "12 percent"])
def test_percent_forms(text: str) -> None:
    assert extract_numbers(text) == [D("12")]


@pytest.mark.parametrize("text", ["$0.42", "42c", "42 cents"])
def test_cent_forms(text: str) -> None:
    assert extract_numbers(text) == [D("0.42")]


def test_brackets_mean_negative() -> None:
    assert extract_numbers("a loss of (3.4)") == [D("-3.4")]


def test_brackets_with_currency_and_scale_are_negative() -> None:
    assert extract_numbers("($3.4m)") == [D("-3400000")]


def test_shares_with_scale() -> None:
    assert extract_numbers("59.5m shares") == [D("59500000")]


@pytest.mark.parametrize("text", ["FY26", "FY2026", "2026", "Q3"])
def test_years_and_period_labels_ignored(text: str) -> None:
    assert extract_numbers(text) == []


# --- controller ruling R45 -------------------------------------------------------------


def test_r45a_bare_year_ignored_but_not_with_comma_or_currency() -> None:
    assert extract_numbers("in 1900 and 2100") == []
    assert extract_numbers("1,950 shares") == [D("1950")]
    assert extract_numbers("$2020") == [D("2020")]
    assert extract_numbers("2020 million") == [D("2020000000")]
    assert extract_numbers("in 2101") == [D("2101")]
    assert extract_numbers("in 1899") == [D("1899")]


@pytest.mark.parametrize(
    "text", ["30 June 2032", "June 30", "1 December", "30th June", "Jun 30, 2032", "5 Sept"]
)
def test_r45b_day_of_month_ignored(text: str) -> None:
    assert extract_numbers(text) == []


def test_r45b_other_numbers_next_to_dates_kept() -> None:
    assert extract_numbers("raised $5m on 30 June 2032") == [D("5000000")]


@pytest.mark.parametrize(
    "text",
    ["Q1", "Q4 2026", "H1", "H2 FY26", "1H26", "2H26", "FY26", "FY2026", "FY26-27", "1H FY27"],
)
def test_r45c_period_labels_ignored(text: str) -> None:
    assert extract_numbers(text) == []


def test_r45d_number_words_not_extracted() -> None:
    assert extract_numbers("a six-year deal with three directors") == []


def test_r45e_ratio_gives_both_numbers() -> None:
    assert extract_numbers("XOF 570:US$1.00") == [D("570"), D("1.00")]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("$25", "25"),
        ("A$25", "25"),
        ("AU$25", "25"),
        ("US$25", "25"),
        ("NZ$25", "25"),
        ("C$25", "25"),
        ("€25", "25"),
        ("£25", "25"),
        ("XOF 25", "25"),
        ("USD 25", "25"),
        ("25k", "25000"),
        ("25 thousand", "25000"),
        ("25m", "25000000"),
        ("25mn", "25000000"),
        ("25 Million", "25000000"),
        ("25b", "25000000000"),
        ("25BN", "25000000000"),
        ("25 billion", "25000000000"),
        ("$25M", "25000000"),
    ],
)
def test_r45f_currencies_and_scales(text: str, expected: str) -> None:
    assert extract_numbers(text) == [D(expected)]


def test_r45g_exact_decimal_matching() -> None:
    assert extract_numbers("$2.9m") == extract_numbers("2,900,000") == [D("2900000")]
    assert extract_numbers("25.0") == extract_numbers("25") == [D("25")]
    assert extract_numbers("25.50") == [D("25.5")]


def test_scale_word_must_end_at_a_word_boundary() -> None:
    assert extract_numbers("12 months and 5 bonus shares") == [D("12"), D("5")]


# --- real ASX strings ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("96,153,845 shares", "96153845"),
        ("XOF 20.25 billion", "20250000000"),
        ("US$35 million", "35000000"),
        ("10.67%", "10.67"),
        ("11.4 million tonnes", "11400000"),
    ],
)
def test_real_asx_strings(text: str, expected: str) -> None:
    assert extract_numbers(text) == [D(expected)]


@pytest.mark.parametrize("text", ["30 June 2032", "Q1 2027"])
def test_real_asx_strings_giving_nothing(text: str) -> None:
    assert extract_numbers(text) == []


def test_ordinals_ignored() -> None:
    assert extract_numbers("the 3rd quarter") == []


# --- check_numbers ---------------------------------------------------------------------


def _summary(**overrides: Any) -> Summary:
    data: dict[str, Any] = {
        "headline": "XYZ raises $25m",
        "announcement_type": "capital_raising",
        "key_points": ["Placement at $0.42 per share", "b", "c"],
        "key_figures": [KeyFigure(label="Raised", value="A$25.0 million", page=2)],
        "sections": [],
        "is_scanned_or_unreadable": False,
    }
    data.update(overrides)
    return Summary(**data)


def _pages(*extra: str) -> list[str]:
    return [f"{TEXT} {e}" for e in extra]


def test_check_passes_when_all_found() -> None:
    texts = _pages("", "XYZ raised $25,000,000 at 42 cents a share.", "")
    result = check_numbers(_summary(), texts)
    assert result.name == "numbers"
    assert result.status == "pass"
    assert result.details["missing"] == []


def test_check_fails_lists_missing() -> None:
    texts = _pages("", "XYZ raised $25,000,000 at 42 cents a share.", "")
    summary = _summary(headline="XYZ raises $26m")
    result = check_numbers(summary, texts)
    assert result.status == "fail"
    assert result.details["missing"] == [{"text": "$26m", "where": "headline"}]


def test_missing_reports_each_place() -> None:
    texts = _pages("only $25m here")
    summary = _summary(
        headline="Raises $26m",
        key_points=["a $27m point", "b", "c"],
        key_figures=[KeyFigure(label="X", value="$28m", page=1)],
        sections=[Section(title="S", points=["a $29m point", "b"])],
    )
    result = check_numbers(summary, texts)
    assert result.status == "fail"
    assert result.details["missing"] == [
        {"text": "$26m", "where": "headline"},
        {"text": "$27m", "where": "key_point"},
        {"text": "$29m", "where": "section"},
        {"text": "$28m", "where": "key_figure", "page": 1},
    ]


@pytest.mark.parametrize("page, ok", [(3, False), (4, True), (5, True), (6, True), (7, False)])
def test_key_figure_on_adjacent_page_passes(page: int, ok: bool) -> None:
    texts = _pages("", "", "", "", "$25m raised", "", "")
    figure = KeyFigure(label="Raised", value="$25m", page=page)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    assert (check_numbers(summary, texts).status == "pass") is ok


def test_key_figure_wrong_page_fails() -> None:
    texts = _pages("$25m raised", "", "", "")
    figure = KeyFigure(label="Raised", value="$25m", page=4)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    result = check_numbers(summary, texts)
    assert result.status == "fail"
    assert result.details["missing"] == [{"text": "$25m", "where": "key_figure", "page": 4}]


def test_key_figure_page_edges() -> None:
    texts = _pages("$25m raised", "", "")
    figure = KeyFigure(label="Raised", value="$25m", page=2)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    assert check_numbers(summary, texts).status == "pass"
    off = KeyFigure(label="Raised", value="$25m", page=99)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[off])
    assert check_numbers(summary, texts).status == "fail"


def test_text_number_may_be_on_any_page() -> None:
    texts = _pages("", "", "", "", "", "$0.42 a share", "$25m")
    summary = _summary(key_figures=[])
    assert check_numbers(summary, texts).status == "pass"


def test_scanned_source_unverifiable() -> None:
    result = check_numbers(_summary(), ["", "", ""])
    assert result.status == "unverifiable"


def test_dates_and_periods_in_summary_do_not_fail() -> None:
    texts = _pages("Placement at 42c.")
    summary = _summary(
        headline="Q1 FY26 update on 30 June 2032",
        key_points=["Due 1 December 2026", "$0.42 a share", "x"],
        key_figures=[],
    )
    assert check_numbers(summary, texts).status == "pass"


def test_bracketed_source_loss_matches_positive_summary() -> None:
    texts = _pages("Net loss (3.4m)")
    summary = _summary(headline="Loss of $3.4m", key_points=["a", "b", "c"], key_figures=[])
    assert check_numbers(summary, texts).status == "pass"


def test_negative_summary_needs_negative_source() -> None:
    texts = _pages("Net profit 3.4 million")
    summary = _summary(headline="Result ($3.4m)", key_points=["a", "b", "c"], key_figures=[])
    assert check_numbers(summary, texts).status == "fail"
