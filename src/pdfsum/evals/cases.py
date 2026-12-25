"""The test set's answer key: what a case's summary must and must not say (``facts.yaml``)."""

from collections import Counter

from pydantic import BaseModel, Field, field_validator


class FactItem(BaseModel):
    """One fact the summary must include, with the figures it must give."""

    id: str
    fact: str
    figures: list[str]


class Facts(BaseModel):
    case_id: str
    reviewed: bool
    """True once a person has checked the model's draft."""
    must_include: list[FactItem] = Field(min_length=1)
    must_not_include: list[str]
    """Known traps, in plain words."""

    @field_validator("must_include")
    @classmethod
    def _unique_ids(cls, value: list[FactItem]) -> list[FactItem]:
        repeated = [i for i, n in Counter(item.id for item in value).items() if n > 1]
        if repeated:
            raise ValueError(f"fact ids are used more than once: {', '.join(repeated)}")
        return value
