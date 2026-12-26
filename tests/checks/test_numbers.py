import time
from decimal import Decimal
from typing import Any

import pytest

from pdfsum.checks.checks import check_numbers, figures_not_in_source
from pdfsum.checks.numbers import extract_figures, extract_numbers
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


def test_brackets_with_scale_are_negative() -> None:
    assert extract_numbers("(3.4m)") == [D("-3400000")]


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
    summary = _summary(headline="Result (3.4m)", key_points=["a", "b", "c"], key_figures=[])
    assert check_numbers(summary, texts).status == "fail"


# --- fix round 1 -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("H1 12.5m", "12500000"),
        ("H1 12%", "12"),
        ("2H 15%", "15"),
        ("1H 12.5m", "12500000"),
        ("H2 150 tonnes", "150"),
        ("FY 12.5m", "12500000"),
        ("HY 25%", "25"),
        ("CY 30 holes", "30"),
    ],
)
def test_c1_period_label_does_not_swallow_next_figure(text: str, expected: str) -> None:
    assert extract_numbers(text) == [D(expected)]


@pytest.mark.parametrize("text", ["FY26", "FY 2026", "1H26", "H1 FY26", "Q3 2027"])
def test_c1_period_labels_still_ignored(text: str) -> None:
    assert extract_numbers(text) == []


def test_c1_spaced_fy_year_that_is_a_figure_is_kept() -> None:
    assert extract_numbers("FY 2000 million") == [D("2000000000")]


def test_i1_metres_with_unit_cue_are_not_millions() -> None:
    assert extract_numbers("12 m @ 3.4 g/t Au") == [D("12"), D("3.4")]
    assert extract_numbers("12m @ 3.4g/t Au") == [D("12"), D("3.4")]
    assert extract_numbers("15 m downhole") == [D("15")]


def test_i1_spaced_single_letter_is_a_scale_only_after_currency() -> None:
    assert extract_numbers("5 m") == [D("5")]
    assert extract_numbers("$5 m") == [D("5000000")]
    assert extract_numbers("5 million") == [D("5000000")]


def test_i1_source_metres_match_summary_metres() -> None:
    texts = _pages("drilled 2,150 m in total")
    summary = _summary(headline="2,150 metres drilled", key_points=["a", "b", "c"], key_figures=[])
    assert check_numbers(summary, texts).status == "pass"


def test_i1_summary_millions_do_not_match_metres() -> None:
    texts = _pages("hole intersected 15 m @ 2 g/t")
    summary = _summary(headline="$15m raised", key_points=["a", "b", "c"], key_figures=[])
    assert check_numbers(summary, texts).status == "fail"


def test_i1_source_ambiguous_m_gives_both_readings() -> None:
    texts = _pages("drilled 2,150 m")
    summary = _summary(headline="2,150,000,000 total", key_points=["a", "b", "c"], key_figures=[])
    assert check_numbers(summary, texts).status == "pass"


def test_i1_dollar_source_matches_spelled_out_summary() -> None:
    texts = _pages("raised $25m")
    summary = _summary(headline="25 million raised", key_points=["a", "b", "c"], key_figures=[])
    assert check_numbers(summary, texts).status == "pass"


def test_i2_leading_minus_is_negative() -> None:
    assert extract_numbers("-3.4%") == [D("-3.4")]
    assert extract_numbers("\u22123.4m") == [D("-3400000")]
    assert extract_numbers("-$3.4m") == [D("-3400000")]
    assert extract_numbers("10-12%") == [D("10"), D("12")]


def _one_point(point: str) -> Summary:
    return _summary(headline="Headline", key_points=[point, "b", "c"], key_figures=[])


def test_i2_profit_does_not_match_source_loss() -> None:
    texts = _pages("Net loss (3.4m)")
    assert check_numbers(_one_point("Profit of $3.4m"), texts).status == "fail"


def test_i2_loss_word_lets_positive_match_source_loss() -> None:
    texts = _pages("Net loss (3.4m)")
    assert check_numbers(_one_point("Loss of $3.4m"), texts).status == "pass"


def test_i2_growth_does_not_match_negative_percent() -> None:
    texts = _pages("Revenue -3.4% on the prior year")
    assert check_numbers(_one_point("revenue grew 3.4%"), texts).status == "fail"
    assert check_numbers(_one_point("revenue fell 3.4%"), texts).status == "pass"


def test_i2_loss_word_must_be_in_the_same_sentence() -> None:
    texts = _pages("Net loss (3.4m)")
    assert check_numbers(_one_point("Loss was seen. Profit of $3.4m"), texts).status == "fail"


def test_i2_key_figure_label_can_carry_the_loss_word() -> None:
    texts = _pages("Net loss (3.4m)")
    figure = KeyFigure(label="Net loss", value="$3.4m", page=1)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    assert check_numbers(summary, texts).status == "pass"


@pytest.mark.parametrize("text", ["(3.4) million", "(3.4)m", "$(3.4)m"])
def test_i3_scale_after_the_bracket(text: str) -> None:
    assert extract_numbers(text) == [D("-3400000")]


def test_i4_currency_code_defeats_the_year_rule() -> None:
    assert extract_numbers("XOF 2000") == [D("2000")]
    assert extract_numbers("USD 1950 per tonne") == [D("1950")]


def test_i4_lowercase_word_is_not_a_currency_code() -> None:
    assert extract_numbers("the 2000") == []


# --- R47: brackets around a currency are asides ----------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("(XOF 14.25 billion)", "14250000000"),
        ("($3.4m)", "3400000"),
        ("(US$35 million)", "35000000"),
        ("(about 12%)", "12"),
        ("(approximately US$35 million)", "35000000"),
    ],
)
def test_r47_bracketed_aside_is_positive(text: str, expected: str) -> None:
    assert extract_numbers(text) == [D(expected)]


@pytest.mark.parametrize(
    "text, expected",
    [("(3.4)", "-3.4"), ("(3,400)", "-3400"), ("(3.4)m", "-3400000"), ("$(3.4)m", "-3400000")],
)
def test_r47_accounting_brackets_are_negative(text: str, expected: str) -> None:
    assert extract_numbers(text) == [D(expected)]


def test_r47_lender_aside_in_source_matches_key_figure() -> None:
    texts = _pages("", "Lenders: AFG Bank Mali (XOF 14.25 billion), as Mandated Lead Arranger")
    figure = KeyFigure(label="AFG facility", value="XOF 14.25 billion", page=2)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    assert check_numbers(summary, texts).status == "pass"


# --- R48: real currency codes; currency beats unit cues --------------------------------


def test_r48_unknown_uppercase_word_is_not_a_currency() -> None:
    for text in ["DDH 15 m from surface", "THE HOLE ENDED AT 15 m", "hole ABC 15 m"]:
        (figure,) = extract_figures(text)
        assert figure.value == D("15"), text
        assert figure.other == (D("15000000"),), text


def test_r48_uppercase_word_metres_are_read_both_ways_like_lowercase() -> None:
    # Same outcome as "drilled 2,150 m" (R46): a bare "m" in the source is read both ways, so a
    # summary "$15m" is accepted, and so is "15 metres". A unit cue ("15 m @ 2 g/t") is strict.
    texts = _pages("DDH 15 m from surface")
    for headline in ["$15m raised", "15 metres drilled"]:
        summary = _summary(headline=headline, key_points=["a", "b", "c"], key_figures=[])
        assert check_numbers(summary, texts).status == "pass", headline
    cued = _pages("DDH 15 m @ 2 g/t from surface")
    summary = _summary(headline="$15m raised", key_points=["a", "b", "c"], key_figures=[])
    assert check_numbers(summary, cued).status == "fail"


def test_r48_agm_year_is_still_ignored() -> None:
    assert extract_numbers("AGM 2026") == []


@pytest.mark.parametrize(
    "text, expected",
    [("XOF 2000", "2000"), ("USD 1950 per tonne", "1950"), ("AUD 25m", "25000000")],
)
def test_r48_real_codes_still_work(text: str, expected: str) -> None:
    assert extract_numbers(text) == [D(expected)]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Placement of $15m @ $0.20 per share", ["15000000", "0.20"]),
        ("a $5m RC drilling programme", ["5000000"]),
        ("$12m interval", ["12000000"]),
        ("12 m @ 3.4 g/t", ["12", "3.4"]),
    ],
)
def test_r48_currency_beats_unit_cue(text: str, expected: list[str]) -> None:
    assert extract_numbers(text) == [D(e) for e in expected]


# --- cents written as cps, cpu or ¢; and tables with the unit in the heading -----------


@pytest.mark.parametrize(
    "text",
    [
        "14.0 cps",
        "14.0cps",
        "14.0 CPS",
        "14.0 cpu",
        "14.0cpu",
        "14.0¢",
        "14.0 ¢",
        "14.0 cents",
        "14.0c",
        "$0.14",
    ],
)
def test_cents_units_give_the_same_value(text: str) -> None:
    assert extract_numbers(text) == [D("0.14")]


@pytest.mark.parametrize("text", ["$14.0 cps", "A$14.0cpu", "$14.0¢", "$14.0 cents"])
def test_a_currency_mark_beats_a_cents_unit(text: str) -> None:
    assert extract_numbers(text) == [D("14")]


@pytest.mark.parametrize("text", ["14.0 c", "14.0 cpsx", "14.0 cpus", "14.0¢x"])
def test_a_cents_unit_must_be_whole(text: str) -> None:
    assert extract_numbers(text) == [D("14")]


def _point_status(point: str, *pages: str) -> str:
    return check_numbers(_one_point(point), _pages(*pages)).status


@pytest.mark.parametrize("summary", ["14.0 cps", "14.0 cents", "14.0¢", "14c", "$0.14"])
@pytest.mark.parametrize("source", ["14.0 cps", "14.0 cents", "14.0 cpu", "14.0¢", "$0.14"])
def test_cents_match_however_they_are_written(summary: str, source: str) -> None:
    assert _point_status(f"Dividend of {summary}", f"A dividend of {source} was paid") == "pass"


_CENTS_TABLES = [
    "Interim dividend (cps) 14.0 13.0",
    "Interim dividend (cents) 14.0 13.0 7.7%",
    "Interim dividend (cents) 14.0 13.0 -7.7%",
    "Distribution CPU 14.0",
    "Dividend (¢) 14.0 - 13.0",
    "Dividend\n14.0 13.0 \nAll amounts in cents per share",
]


@pytest.mark.parametrize("page", _CENTS_TABLES)
@pytest.mark.parametrize("point", ["Dividend of 14.0 cps", "Dividend of 14 cents", "Pays 14c"])
def test_cents_match_a_bare_number_under_a_cents_heading(point: str, page: str) -> None:
    assert _point_status(point, page) == "pass"
    assert figures_not_in_source([point], [page]) == []


def test_the_second_column_of_a_cents_table_is_found() -> None:
    page = "Interim dividend (cents) 14.0 13.0 -7.7%"
    assert _point_status("Up from 13.0 cps", page) == "pass"


# All but two pages also names a cents unit, so only the number's own mark can fail it.
_NOT_FOURTEEN_CENTS = [
    "EPS (cents) 9.0, price $14",
    "EPS (cents) 9.0, price $  14",
    "EPS (cents) 9.0, price $ (14)",
    "EPS (cents) 9.0, price AUD  14",
    "EPS (cents) 9.0, up 14%",
    "EPS (cents) 9.0, up 14  %",
    "EPS (cents) 9.0, up 14  per cent",
    "EPS (cents) 9.0, down (14)%",
    "EPS (cents) 9.0, raised $14m",
    "EPS (cents) 9.0, sold 14m",
    "EPS (cents) 9.0, sold 14 m",
    "EPS (cents) 9.0, sold 14 million",
    "EPS (cents) 9.0, sold 14  million",
    "EPS (cents) 9.0, a 14-million-share issue",
    "EPS (cents) 9.0, mined 14kt",
    "EPS (cents) 9.0, up 14-16%",
    "EPS (cents) 9.0, up 14 to 16%",
    "EPS (cents) 9.0, costs $12-14",
    "EPS (cents) 9.0, costs $12m to 14",
    "EPS (cents) 9.0, costs between $12 and 14",
    "EPS (cents) 9.0, up between 14 and 16%",
    "EPS (cents) 9.0, costs $14 cps",
    "EPS (cents) 9.0, sold 14 trillion",
    "EPS (cents) 9.0. 14 AUD",
    "EPS (cents) 9.0. 14 USD",
    "EPS (cents) 9.0. 14 dollars",
    "EPS (cents) 9.0. 14 US dollars",
    "EPS (cents) 9.0. 14 to 16 dollars",
    "EPS 14 13",
    "EPS (c) 14, up 5 per cent",
]


@pytest.mark.parametrize("page", _NOT_FOURTEEN_CENTS)
def test_cents_do_not_match_a_number_that_is_something_else(page: str) -> None:
    assert _point_status("A loss of 14 cents", page) == "fail"
    assert figures_not_in_source(["14 cents"], [page]) == ["14 cents"]


def test_the_cents_unit_must_be_on_the_same_page_as_the_bare_number() -> None:
    pages = ["Note 14", "Earnings (cents) 9.0"]
    assert _point_status("Dividend of 14 cents", *pages) == "fail"
    assert figures_not_in_source(["14 cents"], pages) == ["14 cents"]


@pytest.mark.parametrize("point", ["Costs $14", "Rose 14%", "Raised 14m", "$14.0 cps"])
@pytest.mark.parametrize("source", ["14 cents", "14.0 cps", "14¢"])
def test_a_marked_number_does_not_match_a_source_in_cents(point: str, source: str) -> None:
    assert _point_status(point, f"Dividend of {source}") == "fail"


def test_a_wrong_number_of_cents_fails() -> None:
    page = "Interim dividend (cps) 14.0 13.0"
    result = check_numbers(_one_point("Dividend of 13.5 cps"), _pages(page))
    assert result.details["missing"] == [{"text": "13.5 cps", "where": "key_point"}]
    assert figures_not_in_source(["13.5 cps"], [page]) == ["13.5 cps"]


def test_bare_cents_keep_the_rule_for_signs() -> None:
    page = "Earnings per share (cents) (3.4) 2.0"
    assert _point_status("Loss of 3.4 cents a share", page) == "pass"
    assert _point_status("Earnings of 3.4 cents a share", page) == "fail"
    assert _point_status("Result of -2.0 cps", page) == "fail"


@pytest.mark.parametrize("page, status", [(3, "fail"), (4, "pass"), (6, "pass"), (7, "fail")])
def test_bare_cents_for_a_key_figure_only_on_its_pages(page: int, status: str) -> None:
    texts = _pages("", "", "", "", "Interim dividend (cps) 14.0 13.0", "", "")
    figure = KeyFigure(label="Interim dividend", value="14.0 cents", page=page)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    assert check_numbers(summary, texts).status == status


# --- ruling R100: cps, cpu and ¢ are read as written and also in cents ------------------

# Ordinary, correct wordings: (summary, PDF page). A wrong hold here wastes a reviewer's time.
_ORDINARY_CPS = [
    ("Dividend 14.0 cps (13.0 cps)", "Dividend 14.0 cps, up from 13.0 cps"),
    ("Dividend 14.0 cps (13.0 cps)", "Dividend (cps) 14.0 13.0"),
    ("Dividend 14.0 cps, up from 13.0 cps", "Dividend 14.0 cps (13.0 cps)"),
    ("Dividend 14.0 cps (13.0 cps)", "Dividend 14.0 cents, up from 13.0 cents"),
    ("Dividend 14.0 cents (13.0 cents)", "Dividend 14.0 cps, up from 13.0 cps"),
    ("Dividend 14.0 cents (13.0 cents)", "Dividend 14.0 cents, up from 13.0 cents"),
    ("Dividend 14.0c (13.0c)", "Dividend (cents) 14.0 13.0"),
    ("Dividend rose from 13.0 to 14.0 cps", "Dividend 14.0 cps, up from 13.0 cps"),
    ("Dividend 14.0 cps, up from 13.0 cps", "Dividend rose from 13.0 to 14.0 cps"),
    ("Guidance is 13.0-14.0 cps", "Guidance is 13.0 cps to 14.0 cps"),
    ("Guidance is 13.0 cps to 14.0 cps", "Guidance is 13.0-14.0 cps"),
    ("Special dividend 14.0 cps", "Special dividend (cps) 14.0 - 100%"),
    ("Special dividend 14.0 cps", "Special dividend (cps) 14.0 \u2013 100%"),
    ("Prior dividend 13.0 cps", "Dividend (cps) 14.0 13.0 \u2013 7.7%"),
    ("Dividend 13.0 cps", "Dividend (cps) 14.0 13.0\n% change 7.7"),
    ("Dividend 14.0 cps", "Financial summary cps A$\n14.0 13.0"),
    ("Dividend 14.0 cps", "Dividend per share (c) 14.0 13.0"),
    ("Dividend 14.0 cps", "Dividend, cent per share 14.0"),
    ("Distribution of 14.0 cpu", "Distribution 14.0 cpu"),
    ("Dividend of 14.0¢", "Dividend of 14.0 ¢"),
    ("Loss of 3.4 cps", "Loss per share (cps) (3.4)"),
    ("Loss of 3.4 cps", "Loss per share (3.4 cps)"),
    ("Loss per share (3.4 cps)", "Loss per share (cps) (3.4)"),
    ("Loss per share (3.4) cps", "Loss per share (cps) (3.4)"),
    ("Result of -3.4 cps", "Result of -3.4 cps"),
    ("Dividend in AUD (14.0 cps)", "Dividend in AUD (cps) 14.0"),
]


@pytest.mark.parametrize("point, page", _ORDINARY_CPS)
def test_r100_ordinary_cps_wordings_pass(point: str, page: str) -> None:
    assert _point_status(point, page) == "pass"
    assert figures_not_in_source([point], [page]) == []


@pytest.mark.parametrize("source", ["Dividend 14.0 cps", "Dividend (cps) 14.0"])
def test_r100_the_unit_may_be_in_the_key_figure_label(source: str) -> None:
    figure = KeyFigure(label="Dividend (cps)", value="14.0", page=1)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    assert check_numbers(summary, _pages(source)).status == "pass"


@pytest.mark.parametrize(
    "point, page",
    [
        ("Dividend 13.5 cps", "Dividend 14.0 cps (13.0 cps)"),
        ("Dividend 14.0 cps (13.5 cps)", "Dividend 14.0 cps (13.0 cps)"),
        ("Dividend of 14 cents", "Dividend of 0.14 cps"),  # a hundred times too much
        ("Profit of 3.4 cents", "Loss per share (3.4 cents)"),
        ("Profit of 3.4 cents", "Loss per share (3.4 cps)"),
        ("Profit of 3.4 cps", "Loss per share (3.4 cents)"),
        ("Profit of 3.4 cps", "Loss per share (cps) (3.4)"),
        ("Loss of -(3.4 cents)", "Profit of 3.4 cents"),
    ],
)
def test_r100_wrong_cents_still_fail(point: str, page: str) -> None:
    assert _point_status(point, page) == "fail"


@pytest.mark.parametrize(
    "page",
    [
        "Dividend (cents) 14.0 \n% change 7.7",
        "Dividend (cents) 14.0 \nmillion shares on issue 9",
        "Summary, cents, A$ \n14.0 9.0",
    ],
)
def test_r100_a_mark_on_another_line_leaves_a_number_bare(page: str) -> None:
    assert _point_status("Dividend of 14 cents", page) == "pass"


@pytest.mark.parametrize(
    "point, page",
    [
        ("Dividend of 14.0 cents", "Dividend per share (c) 14.0 13.0"),
        ("Dividend of 14.0 cents", "Dividend, cent per share 14.0"),
        ("Special dividend 14.0 cents", "Special dividend (cents) 14.0 - 100%"),
        ("Prior dividend 13.0 cents", "Dividend (cents) 14.0 13.0 \u2013 7.7%"),
        ("Dividend 13.0 cents", "Dividend (cents) 14.0 13.0\n% change 7.7"),
    ],
)
def test_r100_known_limits_that_hold_a_correct_summary(point: str, page: str) -> None:
    assert _point_status(point, page) == "fail"


@pytest.mark.parametrize("page", ["Costs $14", "Up 14%", "Drilled 14 m"])
def test_r100_known_limit_cps_as_written_matches_any_number(page: str) -> None:
    assert _point_status("Dividend of 14.0 cps", page) == "pass"


# --- ruling R106, rule 1: a line break before a scale word -----------------------------


@pytest.mark.parametrize(
    "point, page",
    [
        ("About 203.7 million new shares", "with ~203.7 \nmillion New Shares to be issued"),
        ("Up to US$1.75 million", "up to a maximum of US$1.75 \nmillion. Orion\u2019s obligation"),
        ("Raises A$3 million", "COMMITMENTS FOR A$3 \nMILLION PLACEMENT"),
        ("Sales of $5.5 billion", "increased 5.8% to $5.5\t\n  billion, reflecting"),
        ("Raised $3.4 million", "raised $3.4 \nmn in May"),
        ("Loss of $3.4 million", "a result of (3.4 \nmillion) for the half"),
        ("Loss of $3.4 million", "a result of (3.4) \nmillion for the half"),
    ],
)
def test_r106_a_scale_word_may_be_on_the_next_line(point: str, page: str) -> None:
    assert _point_status(point, page) == "pass"
    assert figures_not_in_source([point], [page]) == []


@pytest.mark.parametrize(
    "point, page",
    [
        ("Raised $5 million", "5 \nm"),
        ("Raised $5 million", "US$5 \nm"),
        ("Raised $5 billion", "5 \nb"),
        ("Raised $5,000", "5 \nk"),
        ("About 203.7 million new shares", "with ~203.7 \n\nmillion New Shares"),
        ("About 203.7 million new shares", "with ~203.7 \n \nmillion New Shares"),
        ("About 203.7 million new shares", "with ~203.7  million New Shares"),
        ("About 203.7 million new shares", "with ~203.7 \nmillionaires"),
        ("Up to US$1.76 million", "up to a maximum of US$1.75 \nmillion. Orion\u2019s"),
        ("About 208.7 million new shares", "with ~203.7 \nmillion New Shares"),
        ("Raised $17.5 million", "up 17.5% \nmillion"),
        ("Raised $17.5 million", "down (17.5%) \nmillion"),
        ("Raised $17.5 million", "a dividend of 17.5 cents \nmillion"),
        ("Profit of $3.4 million", "a result of (3.4 \nmillion) for the half"),
        ("Profit of $3.4 million", "a result of (3.4) \nmillion for the half"),
    ],
)
def test_r106_limits_of_a_scale_word_on_the_next_line(point: str, page: str) -> None:
    assert _point_status(point, page) == "fail"


def test_r106_a_number_before_the_line_break_keeps_its_other_readings() -> None:
    page = "Revenue ($000) 18,529 \nMillion Star project update"
    assert _point_status("Revenue of $18.5 million", page) == "pass"
    assert _point_status("Revenue of 18,529", page) == "pass"


@pytest.mark.parametrize(
    "point, page",
    [
        ("Loss of $18.5 million", "NPAT ($000s) (18,529) \nMillion dollars"),
        ("Loss of $18.5 million", "NPAT ($000s) (18,529) \nMillion - 14%"),
        ("Loss of $18.5 million", "NPAT ($000s) (18,529) \nmillion 5%"),
        ("Loss of $3.3 million", "EBIT ($m) 4.1 (3.3) \nMillion dollars unless stated"),
        ("New shares (millions): 3.4", "the new shares (3.4 \nmillion) will"),
        ("Loss of $3.4 million", "the new shares (3.4 \nmillion) will"),
    ],
)
def test_r107_the_next_line_takes_no_reading_away(point: str, page: str) -> None:
    assert _point_status(point, page) == "pass"


@pytest.mark.parametrize(
    "point, page",
    [
        ("Raised $860 million", "Raised $860 FY26\nmillion shares"),
        ("Raised $860 million", "Raised $860 13 FY26\nmillion shares"),
        ("Raised $5 million", "Raised $5 Q1 \nMillion Star project"),
        ("Raised $45 million", "Paid $45 30 June 2026\nmillion"),
    ],
)
def test_r107_a_period_label_is_not_a_gap(point: str, page: str) -> None:
    assert _point_status(point, page) == "fail"


# --- rulings R106 and R107, rule 2: a percentage in brackets that is an ownership share ---

_PALM_VALLEY = (
    "the permit are Echelon Palm Valley Pty Ltd (35%) and Cue Palm Valley Pty Ltd (15%).  \nFor"
)


@pytest.mark.parametrize(
    "point, page",
    [
        ("Echelon holds 35%", _PALM_VALLEY),
        ("Cue holds 15%", _PALM_VALLEY),
        ("EBRD holds 17.5%", "and Development (\u201cEBRD\u201d) (17.5%), which has \nindicated"),
        ("Orion holds 17.5%", 'Orion Resource Partners ("Orion") (17.5%), which has'),
        ("Santos holds 65%", "with Santos QNT Pty Ltd (65%).  These \ntwo new areas"),
        ("Cue holds 15%", "held by Cue Pty. Ltd. (15 per cent); the rest"),
        ("Cue holds 15%", "held by CUE ENERGY LIMITED (15%) and others"),
        ("Cue holds 15%", "held by Cue Inc. (15%), Beta GmbH (5%), and others"),
        ("Beta holds 5%", "held by Cue Inc. (15%), Beta GmbH (5%), and others"),
        ("Cue holds 15%", "held by Cue S.A. (15%), a partner"),
        ("Cue holds 15%", "Losses fell last year. Partners are Cue Ltd (15%), a partner"),
        ("Cue holds 15%", "Net loss\n \nPartners are Cue Ltd (15%), a partner"),
    ],
)
def test_r107_an_ownership_share_in_brackets_is_positive(point: str, page: str) -> None:
    assert _point_status(point, page) == "pass"


_REGIONS = (
    "Sales fell in every region: Australia (17%); New Zealand (12%); and Asia (5%), "
    "all in local currency."
)


@pytest.mark.parametrize(
    "percent, page",
    [
        ("36%", _PALM_VALLEY),
        # Table cells.
        ("5.0%", "Net margin (5.0%) 4.2%"),
        ("17%", "Revenue 100 120 (17%)"),
        ("17%", "Revenue 100 120 (17%), restated"),
        ("5%", "EBITDA margin (5%)"),
        ("5%", "EBITDA margin -(5%), restated"),
        # No sign of ownership straight before the bracket.
        ("17.5%", "Reconstruction and Development (17.5%), which has indicated"),
        ("17%", _REGIONS),
        ("12%", _REGIONS),
        ("5%", _REGIONS),
        ("17%", "Volumes declined in Australia (17%); in New Zealand (12%), and in Asia"),
        ("12%", "Volumes declined in Australia (17%); in New Zealand (12%), and in Asia"),
        ("17%", "Revenue fell to approx. $3 million in Australia (17%), while"),
        ("17%", "Revenue fell vs. the prior period in Australia (17%), while"),
        ("17%", "Revenue dropped sharply (17%), while"),
        ("17%", "Revenue was reduced by weather (17%), while"),
        ("5%", "Sales growth (5%) was below last year"),
        ("5%", "Sales growth was (5%), compared with 3%"),
        ("5%", "Sales growth (5%), restated"),
        ("5%", "Sales growth was limited (5%), compared with 3%"),
        ("5%", "Sales in SA (5%), compared with 3%"),
        ("5%", "Growth (underlying) (5%), compared with 3%"),
        ("5%", "Growth (\u201c3\u201d) (5%), compared with 3%"),
        ("5%", "Alpha Ltd\n(5%), restated"),
        # What follows is a table's, or nothing.
        ("5%", "Alpha Pty Ltd (5%)"),
        ("5%", "Alpha Pty Ltd (5%) \nand others"),
        ("5%", "Alpha Pty Ltd (5%) Up"),
        ("5%", "Alpha Pty Ltd (5%) 3%"),
        # A loss word in the sentence.
        ("17%", "Sales fell at Alpha Pty Ltd (17%); Beta Pty Ltd (12%), and"),
        ("12%", "Sales fell at Alpha Pty Ltd (17%); Beta Pty Ltd (12%), and"),
        ("17%", "Sales fell at Alpha Pty. Ltd. (17%), while"),
        ("12%", "Sales fell at Alpha Pty. Ltd. Australia and Beta Pty Ltd (12%), while"),
        ("17%", "Sales fell vs. FY26 at Alpha Ltd (17%), while"),
        ("17%", "Sales fell approx. A$3 million at Alpha Ltd (17%), while"),
        ("17%", "Sales fell in the U.S. Alpha Ltd (17%), while"),
        ("17%", "Sales were lower \nat Alpha Pty Ltd (17%), while"),
        ("17%", "sales at Alpha Pty Ltd (17%) lower than last year"),
        ("17%", "sales at Alpha Pty Ltd (17%), down on last year"),
        # Percentages only.
        ("$3.4 million", "Alpha Pty Ltd (3.4m), which"),
        ("3.4", "Alpha Pty Ltd (3.4), which"),
    ],
)
def test_r107_other_brackets_stay_negative_only(percent: str, page: str) -> None:
    assert _point_status(f"Rose by {percent}", page) == "fail"


@pytest.mark.parametrize(
    "tail",
    """vs 4%|vs. 4%|to 4%|flat|nmf|bp|basis points|points|compared with 3%|n/a|nm|pp|ppt|pts|bps
    |cps|x""".replace("\n    ", "").split("|"),
)
@pytest.mark.parametrize("label", ["Net margin", "Alpha Pty Ltd"])
def test_r107_table_words_after_the_bracket_keep_it_negative(label: str, tail: str) -> None:
    assert _point_status("Rose by 5%", f"{label} (5%) {tail}") == "fail"


@pytest.mark.parametrize(
    "page", [_PALM_VALLEY, "revenue fell (35%), while", "EBITDA margin (35%) 4.2%"]
)
def test_r106_the_negative_reading_of_a_percentage_stays(page: str) -> None:
    assert _point_status("Fell by 35%", page) == "pass"
    assert _point_status("Change of -35%", page) == "pass"


@pytest.mark.parametrize(
    "page", ["Sales by company: Alpha Pty Ltd (5%), Beta", "Sales dropped at Alpha Ltd (5%), while"]
)
def test_r107_known_limit_a_companys_decline_without_a_loss_word(page: str) -> None:
    assert _point_status("Alpha grew 5%", page) == "pass"


@pytest.mark.parametrize("end", ["", "\n"])
def test_r107_many_bracketed_percentages_are_read_quickly(end: str) -> None:
    page = f"the company Pty Ltd (35%) and others {end}" * 3000
    start = time.perf_counter()
    figures = extract_figures(page)
    assert time.perf_counter() - start < 1
    assert len(figures) == 3000
    assert figures[-1].other == (D("35"),)


# --- ruling R106, rule 3: "cash used in" is a loss word --------------------------------

_CASH_FLOWS = (
    "Consolidated statement of cash flows Current quarter \n$A\u2019000 \n"
    "Year to date \n(3.months) \n$A\u2019000 \n"
    "1.9 Net cash from / (used in) operating \nactivities \n(406) (406) \n"
)


@pytest.mark.parametrize(
    "point",
    [
        "Net cash used in operating activities was $406k.",
        "Cash used for operations was $406k.",
        "The company used in operating activities $406k.",
        "Amounts used in investing activities were $406k.",
        "Amounts used in financing activities were $406k.",
    ],
)
def test_r106_cash_used_is_a_loss_word(point: str) -> None:
    assert _point_status(point, _CASH_FLOWS) == "pass"


@pytest.mark.parametrize(
    "point",
    [
        "Net cash used in operating activities was $407k.",
        "The quarter had a profit of $406k.",
        "The company used $406k.",
        "The $406k was used in drilling.",
        "Net cash used in operating activities. A profit of $406k.",
    ],
)
def test_r106_limits_of_cash_used(point: str) -> None:
    assert _point_status(point, _CASH_FLOWS) == "fail"


def test_r106_used_on_its_own_is_not_a_loss_word() -> None:
    page = "Fuel use against the old set: (5%)"
    assert _point_status("The 320 kW genset used 5% less", f"320 kW genset. {page}") == "fail"


def test_r106_cash_used_in_a_key_figure_label() -> None:
    figure = KeyFigure(label="Net cash used in operating activities", value="$406k", page=1)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    assert check_numbers(summary, _pages(_CASH_FLOWS)).status == "pass"


# --- ruling R106, rule 4: a footnote mark between an amount and its scale word ---------

_GUIDANCE = "(previous guidance $860 13\nmillion to $920 million). This guide continues"


@pytest.mark.parametrize("amount", ["$860 million", "$860", "13 million", "$920 million"])
@pytest.mark.parametrize("page", [_GUIDANCE, _GUIDANCE.replace("13\n", " 13 \n ")])
def test_r106_a_footnote_mark_before_the_scale_word(amount: str, page: str) -> None:
    assert _point_status(f"Guidance was {amount}", page) == "pass"
    assert figures_not_in_source([amount], [page]) == []


@pytest.mark.parametrize(
    "amount, page",
    [
        ("$87.0 million", _GUIDANCE),
        ("$870 million", _GUIDANCE),
        ("$860 million", "guidance $860 13 million to"),
        ("$860 million", "guidance $860 13\n\nmillion to"),
        ("$860 million", "guidance $860 135\nmillion to"),
        ("$860 million", "guidance $860 1.3\nmillion to"),
        ("$860 million", "guidance $860\n13\nmillion to"),
        ("$860 million", "guidance $860 13\nm to"),
        ("$860 million", "guidance 860 13\nmillion to"),
        ("$860 million", "guidance $860k 13\nmillion to"),
        ("$860 million", "a result of $(860) 13\nmillion"),
        ("$860 million", "a result of $(860 13\nmillion)"),
        ("$860 million", "a cost ($860) 13\nmillion"),
    ],
)
def test_r106_limits_of_a_footnote_mark(amount: str, page: str) -> None:
    assert _point_status(f"Guidance was {amount}", page) == "fail"


def test_r106_a_summary_is_still_read_strictly() -> None:
    assert _point_status("Guidance was $860 13\nmillion", "Guidance $860 million, 9") == "fail"


# --- Task 5.8, rule 1: accounting brackets round a currency amount, in a summary --------

_NPAT = "Underlying NPAT ($m) (3.3) 2.9 (214.5)"


def _figure_status(value: str, *pages: str, label: str = "Underlying NPAT, 1H27") -> str:
    figure = KeyFigure(label=label, value=value, page=1)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    return check_numbers(summary, _pages(*pages)).status


@pytest.mark.parametrize(
    "value", ["($3.3) million", "($3.3)m", "(A$3.3) million", "( $3.3 ) million", "(AUD 3.3)m"]
)
@pytest.mark.parametrize("page", [_NPAT, "NPAT (3.3) million", "NPAT $(3.3)m"])
def test_t58_a_scale_after_a_bracketed_amount_makes_it_negative(value: str, page: str) -> None:
    assert _figure_status(value, page) == "pass"
    assert _point_status(f"Underlying NPAT was {value} this half", page) == "pass"


@pytest.mark.parametrize("value", ["($3.3m)", "($3.3 million)", " (A$3.3m) "])
def test_t58_a_key_figure_that_is_one_bracketed_amount_may_be_negative(value: str) -> None:
    assert _figure_status(value, _NPAT) == "pass"


def test_t58_a_key_figure_may_be_a_bracketed_amount_without_a_scale() -> None:
    assert _figure_status("($3.3)", "EPS (3.3) 2.9") == "pass"


@pytest.mark.parametrize("value", ["($6.7) million", "($6.7m)"])
def test_t58_the_positive_reading_of_a_bracketed_amount_stays(value: str) -> None:
    assert _figure_status(value, "Fee of $6.7 million") == "pass"


@pytest.mark.parametrize(
    "value",
    [
        "($3.4) million",
        "($33) million",
        "($2.9) billion",
        "$3.3 million",
        "($3.3m) in the half",  # not the whole value, and the scale is inside: an aside
        "about ($3.3 million)",
        "($3.3%)",
    ],
)
def test_t58_other_key_figures_still_fail(value: str) -> None:
    assert _figure_status(value, _NPAT) == "fail"


@pytest.mark.parametrize(
    "point",
    [
        "Underlying NPAT was positive ($3.3m)",
        "($3.3m)",
        "($3.3 million)",
        "Underlying NPAT was ($3.4) million",
        "Underlying NPAT was ($33) million",
        "Underlying NPAT (about 3.3 million)",
        "Underlying NPAT (XOF 3.3 million)",
    ],
)
def test_t58_in_prose_a_bracketed_amount_stays_an_aside(point: str) -> None:
    assert _point_status(point, _NPAT) == "fail"


def test_t58_a_source_is_read_as_before() -> None:
    """Only a summary gets the negative reading: here the source's fee is a cost of 3.3m."""
    page = "the fee ($3.3) million"
    assert _point_status("A change of -$3.3 million", page) == "fail"
    assert _point_status("A fee of $3.3 million", page) == "pass"


# --- Task 5.8, rule 2, and ruling R110: "m" for metres on both sides --------------------

_DOWNHOLE = "extends to approximately 850m downhole, of which around 10"
_HIT = "Hole 1 returned 15 m @ 2 g/t"


@pytest.mark.parametrize("value", ["approximately 850m", "850m", "850 m", "850 metres", "850"])
def test_t58_metres_match_metres(value: str) -> None:
    assert _figure_status(value, _DOWNHOLE, label="Hole depth") == "pass"
    assert _point_status(f"The hole has a depth of {value}, so far", _DOWNHOLE) == "pass"


@pytest.mark.parametrize(
    "point",
    [
        "The hole reached a depth of 15m",
        "The zone has a width of 15m.",
        "The best length was 15m at 2 g/t",
        "Downhole, the zone is 15m thick",
        "The zone is 15m in length",
        "The body, 15m, starts at a depth of 12 metres",
        "The depth ranges from 12m to 15m",
        "The depth is 12m-15m below surface",
    ],
)
@pytest.mark.parametrize("page", [_HIT, "Hole 1 returned 15m @ 2 g/t"])
def test_r110_a_length_word_gives_the_metres_reading(point: str, page: str) -> None:
    assert _point_status(point, f"{page}, 12m deep") == "pass"


@pytest.mark.parametrize(
    "page", ["Samples were taken at 15m intervals", "a 15m deep vertical hole"]
)
def test_r110_the_source_needs_no_word_of_length(page: str) -> None:
    assert _point_status("Samples are taken at a depth of 15m", page) == "pass"


@pytest.mark.parametrize(
    "value",
    [
        "$850m",
        "A$850m",
        "AUD 850m",
        "$  850m",
        "850m AUD",
        "850m US dollars",
        "$800-850m",
        "$800m to 850m",
        "850m to 900m AUD",
        "850m shares",
        "850m new fully paid shares",
        "800m to 850m options",
        "850m tonnes",
        "800m to 850m tonnes",
        "850m oz",
        "850 million",
        "850mn",
        "850M",
        "850k",
        "850b",
        "850c",
        "860m",
        "85m",
        "(850)m",
        "-850m",
    ],
)
def test_t58_what_is_not_the_same_metres_still_fails(value: str) -> None:
    page = f"{_DOWNHOLE}. Others: 800m deep, 900m deep, $800m"
    assert _point_status(f"The hole depth is {value}, so far", page) == "fail"


@pytest.mark.parametrize(
    "label",
    [
        "Capital raised (A$)",
        "Revenue, A$",
        "Shares issued",
        "Tonnes milled",
        "Drilling cost",
        "X",
        "Tonnes drilled",
        "Tonnes mined, deep pit",
        "Contained ounces, drill-defined",
        "Long-haul passengers",
        "Drilling contract value",
        "Drilling grant",
        "Long-dated bonds",
        "Long service leave provision",
        "Tonnes above a depth of 200 metres",
        "Value of the downhole tools",
        "Smart meters installed",
        "Smart meters under management",
        "Meters deployed",
        "Metres drilled",
        "Meters fitted at depth",
        "Overburden moved (bank cubic metres)",
        "Overburden moved at depth (bcm)",
        "Dam capacity (cubic metres)",
        "Dam capacity to a depth of 20 metres (ML)",
        "Water at depth (GL)",
        "Brine to depth (gallons)",
        "Gross lettable area (square metres)",
        "Ore reserves to a depth of 200 metres",
        "Mineral resource above 200m depth",
        "Contained copper (lb) at depth",
        "Contained copper (Mlb) at depth",
        "Gas in place at depth (GJ)",
        "Gas in place at depth (PJ)",
        "Gas in place at depth (TJ)",
        "Gas in place at depth (Bcf)",
        "Oil in place at depth (MMbbl)",
        "Oil in place at depth (Mbbl)",
        "Contained copper (klb) at depth",
    ],
)
def test_r110_a_key_figure_label_without_a_length_is_not_metres(label: str) -> None:
    assert _figure_status("15m", _HIT, label=label) == "fail"


@pytest.mark.parametrize(
    "point",
    [
        "Cash was 15m at 30 June",
        "Revenue of 15m",
        "15m (A$) raised",
        "15m euros",
        "15m subscribers",
        "15m passengers",
        "15m boe",
        "15m kg of ore",
        "15m CDIs",
        "15m fully paid, ordinary shares",
        "15m was raised for drilling",
        # A length word alone is not enough.
        "Drilling will cost 15m",
        "Drilling capex of 15m",
        "Drilling is funded by 15m in new shares",
        "Drilling, for which AUD is needed, takes 15m",
        "The hole is on ground with 15m passengers a year",
        "The deep pit has 15m boe",
        "The deep pit has 15m cubic metres of water",
        # These are not lengths.
        "The long-term plan is 15m",
        "An in-depth study says 15m",
        "A wide range, up to 15m",
        # The length word is in another sentence.
        "The depth is good. The figure is 15m",
        # Too loose for a length, although it may be one: a wrong fail is the safe side.
        "Hole 1 returned 15m at 2 g/t",
        "Drilled to 15m",
        "The drilling programme takes 15m",
        # Something counted or paid is named, or may follow.
        "Drilling added 15m of indicated tonnes",
        "The deep pit holds 15m of these tonnes",
        "The deep pit moved 15m or more tonnes",
        "At a depth of 200 metres the pit holds 15m of tonnes",
        "At a depth of 200 metres the pit holds 15m of it",
        "At a depth of 200 metres the pit has 15m or more",
        "At a depth of 200 metres the pit has 15m and more",
        "At a depth of 200 metres the pit has 15m in stock",
        "At a depth of 200 metres the pit has 15m-rated walls",
        "At a depth of 200 metres the pit has 15m, all tonnes",
        "At a depth of 200 metres the pit has 15m (Mt)",
        "Smart meters in service rose to 15m",
        "Bank cubic metres moved were 15m",
        "Passengers on long-haul flights reached 15m",
        "The drilling contract is for 15m",
        "The drilling contract is for ¥15m",
        "The downhole tools are for ¥15m",
    ],
)
def test_r110_money_and_counts_are_not_metres(point: str) -> None:
    assert _point_status(point, _HIT) == "fail"


@pytest.mark.parametrize("page", [_HIT, "15m @ 2 g/t"])
def test_t58_money_does_not_match_metres(page: str) -> None:
    assert _point_status("Raised $15m", page) == "fail"


@pytest.mark.parametrize("page", ["costs $850m deep", "850M deep", "850 deep", "850 million deep"])
def test_t58_the_source_must_say_metres_too(page: str) -> None:
    summary, base = "The hole is 850m", {"costs $850m deep", "850 million deep"}
    # A source that says 850 million matches "850m", which may mean that, as it always has.
    assert _point_status(summary, page) == ("pass" if page in base else "fail")


def test_r110_an_answer_key_figure_has_no_context_for_metres() -> None:
    assert figures_not_in_source(["850m"], [_DOWNHOLE]) == ["850m"]


# --- key figure labels, and very long numbers --------------------------------------------


def _labelled(label: str, texts: list[str], page: int = 1) -> list[dict[str, Any]]:
    figure = KeyFigure(label=label, value="$25m", page=page)
    summary = _summary(headline="Headline", key_points=["a", "b", "c"], key_figures=[figure])
    missing: list[dict[str, Any]] = check_numbers(summary, texts).details["missing"]
    return missing


def test_a_figure_in_a_key_figure_label_must_be_in_the_pdf() -> None:
    texts = _pages("$25m raised from 60 million shares", "")
    assert _labelled("Raised at $0.99, a 45% premium", texts) == [
        {"text": "$0.99", "where": "key_figure_label"},
        {"text": "45%", "where": "key_figure_label"},
    ]


def test_a_label_figure_may_be_on_any_page_and_periods_are_no_figures() -> None:
    texts = _pages("$25m raised", "", "", "from 60 million shares, a loss of (3.4%)")
    assert _labelled("1H FY26: raised from 60m shares", texts) == []
    assert _labelled("Raised, after a loss of 3.4%", texts) == []


LONG = "20182019202020212022202320242025"  # the years under a chart, run together


@pytest.mark.parametrize("text", [LONG, f"${LONG}", f"{LONG}m", f"{LONG}0000000000", "1" * 5000])
def test_a_very_long_run_of_digits_does_not_crash_the_check(text: str) -> None:
    texts = _pages(f"XYZ raised $25m at $0.42 a share. {text}")
    assert check_numbers(_summary(key_figures=[]), texts).status == "pass"
    made_up = _summary(headline=f"Raised {LONG}9", key_figures=[])
    assert check_numbers(made_up, texts).status == "fail"
