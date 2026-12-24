"""The summary the model returns, and the notes it makes for one section of a long document.

The models only check types. The shape rules (3-6 key points, headline length, sections for
long documents) are the Task 3.1 check, so a wrongly shaped summary is saved and held for
review instead of being lost.
"""

from typing import Any, Literal

from pydantic import BaseModel, field_validator

AnnouncementType = Literal[
    "results",
    "quarterly_activity",
    "capital_raising",
    "exploration_drilling",
    "director_change",
    "trading_halt",
    "annual_report",
    "investor_presentation",
    "other",
]


class KeyFigure(BaseModel):
    label: str
    value: str
    page: int


class Section(BaseModel):
    title: str
    points: list[str]


class Summary(BaseModel):
    headline: str
    announcement_type: AnnouncementType
    key_points: list[str]
    key_figures: list[KeyFigure]
    sections: list[Section]
    is_scanned_or_unreadable: bool

    @field_validator("announcement_type", mode="before")
    @classmethod
    def _lower_type(cls, value: Any) -> Any:
        # Claude 5.5 models may change the capitalisation of enum values.
        return value.lower() if isinstance(value, str) else value


class Fact(BaseModel):
    text: str
    figures: list[str]
    page: int


class SectionNotes(BaseModel):
    first_page: int
    last_page: int
    facts: list[Fact]
