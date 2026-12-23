import pytest
from pydantic import ValidationError

from pdfsum.config import Settings
from pdfsum.pipeline.ids import IdResult, parse_announcement_id

PATTERN = r"(?<!\d)(\d{8})(?!\d)"


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("02791234.pdf", IdResult("02791234", None)),
        ("BHP_02791234.pdf", IdResult("02791234", None)),
        ("BHP_02791234_02791234.pdf", IdResult("02791234", None)),
        ("BHP_20261221_02791234.pdf", IdResult(None, "ambiguous_announcement_id")),
        ("report.pdf", IdResult(None, "no_announcement_id")),
        ("x_123456789.pdf", IdResult(None, "no_announcement_id")),
        ("x_1234567.pdf", IdResult(None, "no_announcement_id")),
    ],
)
def test_parse_announcement_id(filename: str, expected: IdResult) -> None:
    assert parse_announcement_id(filename, PATTERN) == expected


def test_pattern_without_group_uses_whole_match() -> None:
    assert parse_announcement_id("a_12345678.pdf", r"\d{8}") == IdResult("12345678", None)


def test_pattern_with_group_uses_group() -> None:
    assert parse_announcement_id("ASX-9999.pdf", r"ASX-(\d+)") == IdResult("9999", None)


def test_invalid_pattern_in_settings_fails_fast() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, asx_id_pattern="(unclosed")


def test_arabic_indic_digits_are_not_an_id() -> None:
    assert parse_announcement_id("٠٢٧٩١٢٣٤.pdf", PATTERN) == IdResult(None, "no_announcement_id")


def test_fullwidth_digits_next_to_ascii_id_are_not_ambiguous() -> None:
    name = "２０２６１２２１_02791234.pdf"
    assert parse_announcement_id(name, PATTERN) == IdResult("02791234", None)
