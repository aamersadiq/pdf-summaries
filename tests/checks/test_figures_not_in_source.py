"""The draft's figure check: a date or period with no number to compare is matched as words."""

import pytest

from pdfsum.checks.checks import figures_not_in_source


@pytest.mark.parametrize(
    "page", ["Due 2029.5 kt", "Item 1,2029 here", "Costs $2029", "Code 2029.1", "A 12,2029 x"]
)
def test_a_word_match_is_not_found_inside_a_longer_number(page: str) -> None:
    assert figures_not_in_source(["2029"], [page]) == ["2029"]


@pytest.mark.parametrize(
    "page",
    ["Starts in 2029.", "2028, 2029, 2030", "Later (2029) on", "In 2029, output", "2029"],
)
def test_a_word_match_is_found_in_normal_text(page: str) -> None:
    assert figures_not_in_source(["2029"], [page]) == []
