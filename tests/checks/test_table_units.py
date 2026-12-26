"""The money unit in a table's label or heading (ruling R101).

The table lines are copied from the text of real ASX PDFs, which are not in git.
"""

import time
from typing import Any

import pytest

from pdfsum.checks.checks import check_numbers, figures_not_in_source
from pdfsum.checks.numbers import Figure, extract_figures
from pdfsum.checks.table_units import table_values
from pdfsum.summarise.schema import KeyFigure, Summary

FILLER = "This page has plenty of readable text, enough to count as a text layer for the check."

XERO = """H1 FY27 and Financial highlights (All $ figures are in NZD)
Six months ended 30 September 2026 2025 Change
Operating revenue ($000s) 1,745,305 1,194,193 46%
Average revenue per customer ($) 62.21 49.63 25%
Total lifetime value (LTV) of customers ($b) 22.7 19.6 16%
Gross margin percentage 76.0% 88.5% -12.5pp*
Operating income ($000s)  3 124,499 137,138 -9%
Net profit after tax (NPAT) ($000s) 18,529 134,784 -86%
Basic earnings per share (EPS) ($) 0.11 0.84 -87%
"""
OFX = """1H27 1H26 % change
Turnover ($bn) 19.6 19.1 2.3
Net Operating Income ($m) 89.2 105.0 (15.0)
Underlying EBITDA ($m) 4.0 14.5 (72.4)
Underlying NPAT ($m) (3.3) 2.9 (214.5)
"""
METCASH = """1H27 1H26 Change
Group revenue (incl charge-through) ($m) $10,036.7 $9,609.0 +4.5%
EBIT ($m) $237.6 $240.2 -1.1%
Underlying NPAT ($m)2 $120.7 $126.7 -4.7%
Underlying EPS (cps) 11.0 11.5 -4.3%
Dividend (interim) (c) 8.0 8.5 -5.9%
"""
US1_P5 = """Consolidated statement of cash flows Current quarter
$A\u2019000
Year to date
(3.months)
$A\u2019000
1.2 Payments for
(175) (175)  (a) exploration & evaluation
 (c) production 45 45
 (d) staff costs (107) (107)
1.9 Net cash from / (used in) operating
activities
(406) (406)
"""
US1_P7 = """Current quarter
$A\u2019000
Previous quarter
$A\u2019000
5.1 Bank balances 15 9
5.2 Call deposits 50 294
5.5 Cash and cash equivalents at end of
quarter (should equal item 4.6 above)
65 303
6. Payments to related parties of the entity and their
associates
Current quarter
$A'000
associates included in item 1
81
"""
US1_P8 = """7.4 Total financing facilities
8. Estimated cash available for future operating activities $A\u2019000
8.1 Net cash from / (used in) operating activities (item 1.9) (406)
8.6 Total available funding (item 8.4 + item 8.5) 65
"""
Q001_P7 = """Current quarter
$US\u2019000
Previous quarter
$US\u2019000
5.1 Bank balances 260 61
Current quarter
$Us'000
associates included in item 1
77
"""


def _status(point: str, *pages: str) -> str:
    summary = Summary(
        headline="Headline",
        announcement_type="other",
        key_points=[point, "b", "c"],
        key_figures=[],
        sections=[],
        is_scanned_or_unreadable=False,
    )
    return check_numbers(summary, [f"{FILLER}\n{page}" for page in pages]).status


def _passes(point: str, page: str) -> bool:
    return _status(point, page) == "pass"


# --- the reported faults, on real tables -------------------------------------------------


@pytest.mark.parametrize(
    "point, page",
    [
        ("Net profit after tax of $18.5 million", XERO),
        ("Net profit after tax of $18,529,000", XERO),
        ("Revenue of $1.7 billion, up 46%", XERO),
        ("Revenue of $1,745.3 million", XERO),
        ("Lifetime value of $22.7 billion", XERO),
        ("Turnover of $19.6bn", OFX),
        ("Net operating income of $89.2m, from $105.0m", OFX),
        ("Underlying loss of $3.3m", OFX),
        ("Underlying loss of $3.3 million, from a profit of $2.9 million", OFX),
        ("EBIT of $237.6m", METCASH),
        ("Revenue of $10.0 billion", METCASH),
        ("Underlying NPAT of $120.7 million", METCASH),
        ("Exploration outflow of $175k", US1_P5),
        ("Production receipts of $45k", US1_P5),
        ("Operating cash outflow of A$406,000", US1_P5),
        ("Operating cash outflow of $0.41 million", US1_P5),
        ("Cash of $65k, from $303k", US1_P7),
        ("Related parties were paid $81,000", US1_P7),
        ("Operating cash outflow of $406k", US1_P8),
        ("Funding of $65k", US1_P8),
        ("Bank balances of US$260k", Q001_P7),
        ("Directors were paid US$77k", Q001_P7),
    ],
)
def test_a_figure_with_its_unit_in_the_table_is_found(point: str, page: str) -> None:
    assert _passes(point, page)
    assert figures_not_in_source([point], [page]) == []


@pytest.mark.parametrize(
    "point, page",
    [
        ("Net profit after tax of $18.5 billion", XERO),
        ("Net profit after tax of $18.5k", XERO),
        ("Net profit after tax of $19.5 million", XERO),
        ("Revenue per customer of $62.21 million", XERO),  # ($) is not a money unit
        ("Gross margin of $76.0 million", XERO),
        ("Gross margin down $12.5 million", XERO),
        ("Earnings of $0.84 million", XERO),
        ("Turnover of $19.6m", OFX),
        ("Net operating income of $89.3m", OFX),
        ("Underlying profit of $3.3m", OFX),
        ("Underlying NPAT of $2m", METCASH),  # the note mark in "($m)2"
        ("EBIT fell $1.1 million", METCASH),
        ("EPS of $11.0 million", METCASH),
        ("Dividend of $8.0 million", METCASH),
        ("Operating cash inflow of $406k", US1_P5),
        ("Cash of $65 million", US1_P7),
    ],
)
def test_a_wrong_figure_still_fails(point: str, page: str) -> None:
    assert not _passes(point, page)


# --- rule 1: spellings -------------------------------------------------------------------


@pytest.mark.parametrize(
    "unit, amount",
    [
        ("$m", "$4.2 million"),
        ("($m)", "$4.2 million"),
        ("($M)", "$4.2 million"),
        ("A$m", "$4.2 million"),
        ("(US$m)", "$4.2 million"),
        ("US$ million", "$4.2 million"),
        ("$ million", "$4.2 million"),
        ("$b", "$4.2 billion"),
        ("($b)", "$4.2 billion"),
        ("$bn", "$4.2 billion"),
        ("$000", "$4,200"),
        ("($000s)", "$4,200"),
        ("$'000", "$4,200"),
        ("$\u2018000", "$4,200"),
        ("$\u2019000", "$4,200"),
        ("A$'000", "$4,200"),
        ("$A\u2019000", "$4,200"),
        ("$US\u2019000", "$4,200"),
        ("$Us'000", "$4,200"),
        ("$ thousand", "$4,200"),
        ("$ thousands", "$4,200"),
        ("in thousands of dollars", "$4,200"),
        ("in thousands of Australian dollars", "$4,200"),
        ("(in millions of US dollars)", "$4.2 million"),
        ("in millions of New Zealand dollars", "$4.2 million"),
    ],
)
def test_money_units_in_a_row_and_in_a_heading(unit: str, amount: str) -> None:
    assert _passes(f"Revenue of {amount}", f"Revenue {unit} 4.2 3.9")
    assert _passes(f"Revenue of {amount}", f"Results {unit}\nRevenue 4.2 3.9")


@pytest.mark.parametrize(
    "unit",
    [
        "(m)",
        "m",
        "($)",
        "$",
        "$4.0 m",
        "$000,000",
        "$0005",
        "5$m",
        "$max",
        "millions",
        "in millions of shares",
        "('000)",
        "$\nm",
    ],
)
def test_not_a_money_unit(unit: str) -> None:
    for page in (f"Revenue {unit} 4.2 3.9", f"Results {unit}\nRevenue 4.2 3.9"):
        assert not _passes("Revenue of $4.2 million", page)
        assert not _passes("Revenue of $4,200", page)


def test_an_amount_in_prose_is_not_a_unit() -> None:
    page = "EBITDA was $4.0 m and margin rose.\nStaff 85.2 and 90.5\nIt cost US$1 million over 12"
    assert not _passes("Costs of $85.2 million", page)
    assert not _passes("Costs of $12 million", page)


# --- rule 2: a row's unit ----------------------------------------------------------------


def test_a_row_unit_stays_on_its_line_and_after_the_unit() -> None:
    page = "Note 7.5 Revenue ($m) 89.2\nCustomers 51.4"
    assert _passes("Revenue of $89.2m", page)
    assert not _passes("Costs of $7.5m", page)
    assert not _passes("Costs of $51.4m", page)


@pytest.mark.parametrize(
    "other", ["(cps)", "(%)", "(c)", "(cents)", "($)", "(A$)", "('000)", "(x)"]
)
def test_another_bracketed_unit_ends_the_money_unit(other: str) -> None:
    page = f"Revenue ($m) 89.2 Return {other} 11.5"
    assert _passes("Revenue of $89.2m", page)
    assert not _passes("Return of $11.5m", page)


def test_two_money_units_on_one_line() -> None:
    page = "Revenue ($m) 89.2 Costs ($000) 11.5"
    assert _passes("Revenue of $89.2m and costs of $11,500", page)
    assert not _passes("Costs of $11.5m", page)
    assert not _passes("Revenue of $89,200", page)


# --- rule 3: a heading's unit ------------------------------------------------------------


def test_two_headings_on_one_page() -> None:
    page = "Results $m\nRevenue 89.2\nCash $000\nBank 11.5"
    assert _passes("Revenue of $89.2m and cash of $11,500", page)
    assert not _passes("Cash of $11.5m", page)
    assert not _passes("Revenue of $89,200", page)


def test_a_row_unit_ends_the_heading_unit() -> None:
    page = "Results $m\nRevenue 89.2\nCosts 7.5 ($000) 11.5\nStaff 51.4"
    assert _passes("Revenue of $89.2m and costs of $11,500", page)
    assert not _passes("Costs of $7.5m", page)
    assert not _passes("Staff of $51.4m", page)
    assert not _passes("Staff of $51,400", page)


def test_years_beside_the_unit_leave_it_a_heading() -> None:
    assert _passes("Revenue of $89.2m", "30 June 2026 $m 2026 2025 FY26\nRevenue 89.2 105.0")


def test_a_heading_unit_never_crosses_to_another_page() -> None:
    assert _status("Revenue of $89.2m", "Results $m", "Revenue 89.2") == "fail"


def test_a_row_with_its_own_unit_is_not_under_the_heading_unit() -> None:
    page = "Results $m\nRevenue 89.2\nEarnings per share (cps) 11.5\nProfit 7.4"
    assert _passes("Revenue of $89.2m and profit of $7.4m", page)
    assert not _passes("Earnings of $11.5m", page)


# --- item numbers under a heading unit (ruling R102) ----------------------------------------

Q001_P5 = """$US\u2019000
1. Cash flows from operating activities
144 144 1.1 Receipts from customers
1.2 Payments for
 (c) production (60) (60)
"""
Q001_P8 = """8. Estimated cash available for future operating activities $US\u2019000
8.2 (Payments for exploration & evaluation classified as investing
activities) (item 2.1(d))
8.6 Total available funding (item 8.4 + item 8.5) 260
8.7 Estimated quarters of funding available (item 8.6 divided by
item 8.3) 1.53
 8.8.1 Does the entity expect that it will continue
"""


@pytest.mark.parametrize(
    "amount, lines",
    [
        ("$5.1k", "5.1 Bank balances 260 61"),
        ("$8,000", "8. Estimated cash available"),
        ("$8,000", "8 Estimated cash available"),
        ("$8.2k", "8.2 (Payments for exploration"),
        ("$7.1k", "7.1 - Relates to short terms loans"),
        ("$8.8k", " 8.8.1 Does the entity expect"),
        ("$13.5k", ")13.5 Proceeds from borrowings 380 380"),
        ("$1.1k", "144 144 1.1 Receipts from customers"),
        ("$1.2k", "1.1 Receipts from customers 1.2 Payments for (175) (175)"),
        ("$4.6k", "quarter (should equal item 4.6 above)"),
        ("$8.4k", "Total (item 8.4 + item 8.5) 65"),
        ("$8.5k", "Total (item 8.4 + item 8.5) 65"),
        ("$8.1k", "Sum of items 8.1 to 8.3"),
        ("$8.3k", "Sum of items 8.1 to 8.3"),
        ("$8.3k", "Sum of items 8.1-8.3"),
        ("$6.2k", "shown in items 6.1 or 6.2, your report"),
        ("$1,000", "associates included in item 1"),
        ("$2.1k", "activities) (item 2.1(d))"),
        ("$8.3k", "funding available (item 8.6 divided by\nitem 8.3) 1.53"),
        ("$8.7k", "If item 8.7 is less than 2 quarters"),
        ("$8.7k", "net cash inflow, answer item 8.7 as N/A"),
        ("$4.6k", "Cash, see item 4.6"),
        ("$4.6k", "Cash, refer to item 4.6"),
    ],
)
def test_an_item_number_is_not_money(amount: str, lines: str) -> None:
    assert not _passes(f"Paid {amount}", f"$A\u2019000\n{lines}")


@pytest.mark.parametrize(
    "amount, lines",
    [
        ("$260k and $61k", "5.1 Bank balances 260 61"),
        ("$380k", ")13.5 Proceeds from borrowings 380 380"),
        ("$144k", "144 144 1.1 Receipts from customers"),
        ("$65k", "8.6 Total available funding (item 8.4 + item 8.5) 65"),
        ("$81,000", "associates included in item 1\n81"),
        ("$5.1k and $4.9k", "5.1 4.9"),
        ("$5.1k", "5.1"),
        ("$45k", "5.4 Other 45"),
        ("$12.5k and $8.1k", "Significant items 12.5 8.1"),  # no reference: a row of amounts
        ("$4.2k and $3.9k", "Revenue 4.2 3.9 up on last year"),
        ("$89.2k", "Revenue 89.2 Costs 51.4"),
    ],
)
def test_the_amounts_beside_item_numbers_stay(amount: str, lines: str) -> None:
    assert _passes(f"Received {amount}", f"$A\u2019000\n{lines}")


def test_item_numbers_in_the_real_appendix_5b() -> None:
    assert _passes("Receipts of $144k and production outflow of $60k", Q001_P5)
    assert _passes("Funding of $260k", Q001_P8)
    for amount in ("$1,000", "$1.1k", "$1.2k"):
        assert not _passes(f"Paid {amount}", Q001_P5)
    for amount in ("$8,000", "$2.1k", "$8.2k", "$8.4k", "$8.5k", "$8.6k", "$8.3k", "$8.8k"):
        assert not _passes(f"Paid {amount}", Q001_P8)


@pytest.mark.parametrize("line", ["65 Cash at bank", "Revenue 6.5 Costs 3.9"])
def test_known_limit_an_amount_that_looks_like_an_item_number(line: str) -> None:
    assert not _passes("Amounts of $65k", f"$A\u2019000\n{line}")
    assert not _passes("Amounts of $6.5k", f"$A\u2019000\n{line}")


def test_a_row_unit_is_not_changed_by_the_item_rule() -> None:
    assert _passes("Revenue of $4.2m", "Revenue ($m) 4.2 Up on last year")


# --- period labels, other units and spellings (ruling R103) ---------------------------------


@pytest.mark.parametrize(
    "heading",
    [
        "$m 1Q27 1Q26",
        "$m Q1 FY27 Q1 FY26",
        "$m 1Q'27 1Q'26",
        "$m Q1-27 Q1-26",
        "$m 1Q 2Q",
        "$m 1H\u201927 1H\u201926",
        "$m 9M27 9M26",
        "$m Jun-26 Jun-25",
        "$m 30-Jun-26 30-Jun-25",
        "$m June 2026 June 2025",
        "$m 52 weeks 52 weeks",
        "$m 26-week 26-week",
        "$m (6 months) (12 months)",
        "$m Year to date (3.months)",
        "$m Year to date (3 \nmonths)",
        "$m over 3 years",
        "$m Note",
        "$m (note 3)",
        "$m (notes 3 and 4)",
        "$m, refer to note 3",
        "$m, refer note 3",
        "$m 6 months 12 months",
        "$m for 30 days",
        "$m over 1 year",
        "$m 12-month",
        "$m 52 weeks ended 28 June 2026",
        "$m 26 weeks ended",
        "$m 12 months ended 30 June 2026 12 months ended 30 June 2025",
        "$m 12-month ended 30 June 2026",
        "$m, see note 3",
        "$m, see notes 3 and 4",
        "$m, see notes 3",
    ],
)
def test_a_period_or_note_after_the_unit_leaves_it_a_heading(heading: str) -> None:
    page = f"Amounts in {heading}\nRevenue 120.3 110.2"
    assert _passes("Revenue of $120.3 million", page)
    for label in range(1, 53):
        assert not _passes(f"Revenue of ${label}m", page)


# Ordinary rows with a period or a note beside an amount in `$m` (ruling R104): the page, and the
# amounts that must be found. When in doubt, a number is an amount.
_AMOUNTS_BY_PERIODS = [
    ("Revenue ($m) 120.3 year on year growth", ["120.3"]),
    ("Revenue ($m) 120.3 year-on-year", ["120.3"]),
    ("$m\nRevenue 120.3 Year ended 30 June", ["120.3"]),
    ("$m\nReceipts 120 Year to date 230", ["120", "230"]),
    ("$m\nReceipts 120 Quarter 2 45", ["120", "45"]),
    ("$m\nReceipts 120 Quarter on quarter 45", ["120", "45"]),
    ("Debt ($m) 45.2 Years to maturity 3.2", ["45.2"]),
    ("Debt ($m) 45 Years to maturity 3.2", ["45"]),
    ("$m\nRevenue 45 Month end 60", ["45", "60"]),
    ("$m\nRevenue 45 Year ended 60", ["45", "60"]),
    ("$m\nRevenue 45 Weeks to 28 June 60", ["45", "60"]),
    ("$m\nExceptional item 45 60", ["45", "60"]),
    ("$m\nExceptional item (45) 60", ["60"]),
    ("$m\nSignificant items 12.5 8.1", ["12.5", "8.1"]),
    ("$m\nSignificant items 12.5 - 8.1", ["12.5", "8.1"]),
    ("$m\nProfit (including significant item 4.5) 60", ["4.5", "60"]),
    ("$m\nTax, see item 3 45 60", ["45", "60"]),
    ("$m\nRevenue 45 Weeks 120.3", ["45", "120.3"]),
    ("$m\nRevenue 45 year 60", ["45", "60"]),
    ("$m\nRevenue 1,120 days 60", ["1,120", "60"]),
    ("$m\nRevenue 45.2 weeks 60", ["45.2", "60"]),
    ("$m\nRevenue 45 60 for 12 months", ["45", "60"]),
    ("$m\nRevenue 45 52 weeks", ["45"]),
    ("$m\nLease 12-month 45 60", ["45", "60"]),
    ("$m\nLoans due in 1 year 45 60", ["45", "60"]),
    ("$m\nRevenue 1Q27 45 1Q26 60", ["45", "60"]),
    ("$m\nConvertible note 45 60", ["45", "60"]),
    ("$m\nPromissory note 45 60", ["45", "60"]),
    ("$m\nLoan notes 45 and 60", ["45", "60"]),
    ("$m\nTax (note 3) 45 60", ["45", "60"]),
    ("$m\nTax, see note 3 45 60", ["45", "60"]),
    ("$m\nTax, refer to note 3, 45 60", ["45", "60"]),
    ("$m\nNote 3 Tax 45 60", ["45", "60"]),
]


@pytest.mark.parametrize("page, amounts", _AMOUNTS_BY_PERIODS)
def test_amounts_beside_periods_and_notes_are_found(page: str, amounts: list[str]) -> None:
    for amount in amounts:
        assert _passes(f"An amount of ${amount} million", page)


def test_a_number_before_a_period_word_keeps_the_unit_on_its_row() -> None:
    page = "Revenue ($m) 120.3 year on year growth\nCustomers 450 Staff 30"
    assert not _passes("Revenue of $450 million", page)


@pytest.mark.parametrize("line", ["Tax (note 3) 45", "Note 3 Tax 45", "Tax, see note 3 45"])
def test_a_note_reference_is_not_money(line: str) -> None:
    assert not _passes("An amount of $3 million", f"$m\n{line}")


@pytest.mark.parametrize("start", ["Revenue 45", "Revenue (45", "Revenue (45.", "see note 45"])
def test_a_long_gap_after_a_number_is_fast(start: str) -> None:
    text = f"$m\n{start}{' ' * 20_000}x"
    figures = extract_figures(text)
    began = time.perf_counter()
    table_values(text, figures)
    assert time.perf_counter() - began < 1  # it takes milliseconds; a slow pattern, many seconds


def test_known_limits_of_period_labels() -> None:
    # A row's unit with a period and no amount acts as a heading.
    assert _passes("Staff of $450m", "Undrawn ($m) for 12 months\nStaff 450")
    # A plural before "ended" is a period, even when 45 is an amount.
    assert not _passes("Revenue of $45m", "$m\nRevenue 45 Weeks ended 28 June")


def test_a_period_after_the_second_unit_of_a_heading() -> None:
    page = "Current quarter $A'000 Year to date (6 months)\nReceipts 120 230"
    assert _passes("Receipts of $120k", page)
    assert not _passes("Receipts of $6k", page)


def test_a_figure_after_a_period_keeps_the_unit_on_its_row() -> None:
    page = "Revenue ($m) 1Q27 120.3 note 4 110.2\nCustomers 51.4"
    assert _passes("Revenue of $120.3m, from $110.2m", page)
    assert not _passes("Revenue of $51.4m", page)


@pytest.mark.parametrize(
    "row", ["Convertible notes 45 60", "Declines -45", "Marketing 45", "Q1 45", "In June 2026 45"]
)
def test_an_amount_is_not_taken_for_a_period_or_note(row: str) -> None:
    sign = "loss" if "-" in row else "amount"
    assert _passes(f"An {sign} of $45m", f"Results $m\n{row}")


@pytest.mark.parametrize("unit", ["($)", "(cps)", "(c)", "(%)"])
def test_another_unit_anywhere_on_a_line_keeps_the_heading_off_it(unit: str) -> None:
    page = f"Results $'000\n62.21 49.63 ARPU {unit}\n4,414 4,100 Subscribers"
    assert not _passes("ARPU of $62,210", page)
    assert _passes("An amount of $4,414,000", page)


def test_values_printed_before_their_label() -> None:
    page = "18,529 134,784 NPAT ($000s)\n62.21 49.63 ARPU ($)\n4,414 4,100 Subscribers"
    assert not _passes("ARPU of $62,210", page)
    assert not _passes("NPAT of $18.5 million", page)  # a known limit


def test_an_item_letter_after_the_amounts_is_not_cents() -> None:
    assert _passes("An outflow of $60k", "$A'000\n(60) (60) (c) production")
    assert _passes("An inflow of $60k", "$A'000\n60 60 (c) production")


@pytest.mark.parametrize(
    "line", ["Cents", "cps", "(cents)", "Cents Cents", "(cps) (cps)", "\u00a2", "cents per share"]
)
def test_a_line_with_only_a_cents_unit_ends_a_heading(line: str) -> None:
    assert not _passes("Profit of $14,200", f"$'000\nRevenue 100\n{line}\nBasic EPS 14.2")
    # Real lines end in a space. Without it, "100\nCents" is 100 cents, as before.
    page = f"$'000 \nRevenue 100 \n{line} \nBasic EPS 14.2 "
    assert _passes("Revenue of $100k", page)
    assert not _passes("Profit of $14,200", page)
    assert _passes("Cash of $7k", f"{page}\n$'000\nCash 7")


@pytest.mark.parametrize(
    "point, page",
    [
        ("Revenue of $124.5 million", "Consolidated$'000\nRevenue 124,499 1"),
        ("NPAT of $18.5 million", "NPAT $m\u00b9 18.5"),
        ("NPAT of $18.5 million", "NPAT ($m)\u00b2 18.5"),
        ("NPAT of $18.5 million", "NPAT ($m\u2074) 18.5"),
        ("NPAT of $18,500", "NPAT $000\u00b9 18.5"),
        ("NPAT of $18.5 million", "NPAT S$m 18.5"),
        ("NPAT of $18.5 million", "NPAT HK$m 18.5"),
        ("NPAT of $18,500", "NPAT $ '000 18.5"),
        ("NPAT of $18,500", "NPAT A$ \u2019000 18.5"),
    ],
)
def test_more_spellings_of_a_money_unit(point: str, page: str) -> None:
    assert _passes(point, page)


@pytest.mark.parametrize("unit", ["2026$'000", "2026A$'000", "2026US$'000", "$4.0 m", "$ 000"])
def test_a_digit_before_the_unit_still_excludes_it(unit: str) -> None:
    assert not _passes("Revenue of $124,499,000", f"Results {unit}\nRevenue 124,499")
    assert not _passes("Revenue of $124,499 million", f"Results {unit}\nRevenue 124,499")


def test_a_long_page_is_read_in_one_pass() -> None:
    class Counted(list[Figure]):
        reads = 0

        def __getitem__(self, index: Any) -> Any:
            Counted.reads += 1
            return super().__getitem__(index)

        def __iter__(self) -> Any:
            for figure in super().__iter__():
                Counted.reads += 1
                yield figure

    text = "Results $m\n" + "Revenue 89.2 105.0\n" * 500
    figures = Counted(extract_figures(text))
    assert table_values(text, figures) == {89_200_000, 105_000_000}
    assert Counted.reads <= 5 * len(figures)


# --- rule 4: which figures ---------------------------------------------------------------


def test_a_currency_mark_is_allowed_in_a_row_but_not_under_a_heading() -> None:
    assert _passes("EBIT of $237.6m", "EBIT ($m) $237.6")
    assert not _passes("EBIT of $237.6m", "Results ($m)\nEBIT $237.6")


@pytest.mark.parametrize("figure", ["11.5%", "11.5 %", "11.5 per cent", "11.5c", "11.5 cps"])
@pytest.mark.parametrize("break_", [" ", "\n"])
def test_a_figure_with_a_mark_has_no_added_reading(figure: str, break_: str) -> None:
    assert not _passes("Revenue of $11.5m", f"Results ($m){break_}Margin {figure}")


@pytest.mark.parametrize(
    "figure", ["11.5k", "11.5 thousand", "11.5kt", "11.5x", "11.5pp", "11.5-12%"]
)
@pytest.mark.parametrize("break_", [" ", "\n"])
def test_a_figure_with_a_scale_or_unit_has_no_added_reading(figure: str, break_: str) -> None:
    assert not _passes("Revenue of $11.5m", f"Results ($m){break_}Margin {figure}")


@pytest.mark.parametrize("page", ["NPAT ($m) (3.3)", "NPAT ($m) -3.3", "Results $m\nNPAT (3.3)"])
def test_signs_keep_their_meaning(page: str) -> None:
    assert _passes("A loss of $3.3m", page)
    assert _passes("A result of -$3.3m", page)
    assert not _passes("A profit of $3.3m", page)


# --- rule 5: which summary figures -------------------------------------------------------


@pytest.mark.parametrize("figure", ["18,529,000", "18,529,000%", "1,852,900,000 cents"])
def test_a_summary_figure_needs_a_scale_or_a_currency(figure: str) -> None:
    assert not _passes(f"NPAT of {figure}", "NPAT ($000s) 18,529")


@pytest.mark.parametrize("figure", ["$18,529,000", "AUD 18,529,000", "18.529 million", "18.5m"])
def test_a_scale_or_a_currency_is_enough(figure: str) -> None:
    assert _passes(f"NPAT of {figure}", "NPAT ($000s) 18,529")


# --- rule 6: rounding --------------------------------------------------------------------


@pytest.mark.parametrize(
    "figure, cell, found",
    [
        ("$18.5 million", "18,529", True),
        ("$19 million", "18,529", True),
        ("$18.53 million", "18,529", True),
        ("$18.6 million", "18,529", False),
        ("$18.4 million", "18,529", False),
        ("$18 million", "18,529", False),
        ("$20 million", "18,529", False),  # one significant digit
        ("$20 million", "20,000", True),  # exact
        ("$20.0 million", "19,960", True),  # three
        ("$20.0 million", "19,949", False),
        ("$2 million", "2,000", True),
        ("$2 million", "2,029", False),
        ("$2.0 million", "2,029", True),
        ("$0.5 million", "529", False),
        ("$0.5 million", "500", True),
        ("$0.53 million", "529", True),
        ("$18.5 million", "18,450", True),  # half up
        ("$18.5 million", "18,449", False),
        ("$18.5 million", "18,550", False),
        ("$120 million", "120,400", True),  # to the last digit written, not the last non-zero
        ("$120 million", "118,000", False),
        ("$1.7 billion", "1,745,305", True),
        ("$18,530,000", "18,529", False),  # no scale word: exact only
    ],
)
def test_rounding(figure: str, cell: str, found: bool) -> None:
    assert _passes(f"Revenue of {figure}", f"Revenue ($000s) {cell}") is found


def test_a_loss_is_rounded_by_its_size() -> None:
    assert _passes("A loss of $18.5 million", "NPAT ($000s) (18,450)")
    assert not _passes("A loss of $18.4 million", "NPAT ($000s) (18,450)")


@pytest.mark.parametrize(
    "page", ["NPAT $18.529 million", "NPAT 18,529 thousand", "NPAT $18,529,000"]
)
def test_a_number_with_its_own_scale_is_never_rounded(page: str) -> None:
    assert not _passes("NPAT of $18.5 million", page)


# --- rule 7: pages -----------------------------------------------------------------------


@pytest.mark.parametrize("page, status", [(1, "pass"), (2, "pass"), (3, "fail")])
def test_a_key_figure_counts_only_on_its_pages(page: int, status: str) -> None:
    summary = Summary(
        headline="Headline",
        announcement_type="other",
        key_points=["a", "b", "c"],
        key_figures=[KeyFigure(label="NPAT", value="$18.5 million", page=page)],
        sections=[],
        is_scanned_or_unreadable=False,
    )
    pages = [f"{FILLER}\nNPAT ($000s) 18,529", FILLER, FILLER]
    assert check_numbers(summary, pages).status == status


# --- known limits, and what stays the same -----------------------------------------------


@pytest.mark.parametrize(
    "point, page",
    [
        ("A loss of $15.0m", OFX),  # the "% change" column has no mark of its own
        ("Operating income of $3,000", XERO),  # a note number with a space before it
        ("Paid $7,000", "Results $'000\nPlaced under rule 7"),
        ("Revenue of $4,414", "Results $'000\nSubscribers 4.414"),  # a count of customers
        ("NPAT of $12m", "NPAT ($m)12 18.5"),  # a note mark of two digits
        ("Cash of $89.2 thousand", "Results $m $'000\nCash 89.2 11.5"),  # the last unit counts
    ],
)
def test_known_limits_that_pass(point: str, page: str) -> None:
    assert _passes(point, page)


def test_the_plain_readings_stay() -> None:
    page = "Revenue ($m) 89.2 (15.0)"
    assert _passes("Revenue of 89.2, a fall of 15.0%", page)


def test_no_unit_adds_nothing() -> None:
    text = "Revenue 89.2 and $105.0 and 12 m @ 3 g/t"
    assert table_values(text, extract_figures(text)) == set()


def test_a_very_long_number_does_not_stop_the_check() -> None:
    assert _passes("Revenue of $4.2 billion", f"Results ($bn)\nReference {'9' * 28}\nRevenue 4.2")
