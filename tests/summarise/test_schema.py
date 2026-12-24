from typing import get_args

import pytest
from pydantic import ValidationError

from pdfsum.summarise.schema import (
    AnnouncementType,
    Fact,
    KeyFigure,
    Section,
    SectionNotes,
    Summary,
)


def _summary() -> Summary:
    return Summary(
        headline="XYZ raises $25m via placement at $0.42",
        announcement_type="capital_raising",
        key_points=["a", "b", "c"],
        key_figures=[KeyFigure(label="Amount raised", value="$25.0m", page=1)],
        sections=[Section(title="Financial results", points=["x", "y"])],
        is_scanned_or_unreadable=False,
    )


def test_summary_round_trip_json() -> None:
    summary = _summary()
    assert Summary.model_validate_json(summary.model_dump_json()) == summary


def test_announcement_types_are_the_nine_values() -> None:
    assert set(get_args(AnnouncementType)) == {
        "results",
        "quarterly_activity",
        "capital_raising",
        "exploration_drilling",
        "director_change",
        "trading_halt",
        "annual_report",
        "investor_presentation",
        "other",
    }


def test_unknown_announcement_type_is_rejected() -> None:
    data = _summary().model_dump()
    data["announcement_type"] = "gossip"
    with pytest.raises(ValidationError):
        Summary.model_validate(data)


def test_schema_does_not_enforce_shape_rules() -> None:
    # Shape rules (3-6 points, headline length) are the Task 3.1 check, so a wrong shape
    # is saved and held for review, never lost.
    data = _summary().model_dump()
    data["headline"] = "x" * 500
    data["key_points"] = []
    assert Summary.model_validate(data).key_points == []


def test_section_notes_round_trip() -> None:
    notes = SectionNotes(
        first_page=1,
        last_page=40,
        facts=[Fact(text="Revenue rose", figures=["$1.2bn"], page=3)],
    )
    assert SectionNotes.model_validate_json(notes.model_dump_json()) == notes


def test_announcement_type_is_lower_cased_before_validation() -> None:
    data = _summary().model_dump()
    data["announcement_type"] = "Capital_Raising"
    assert Summary.model_validate(data).announcement_type == "capital_raising"
