"""The facts of one eval case."""

from typing import Any

import pytest
from pydantic import ValidationError

from pdfsum.evals.cases import Facts


def _data(**changes: Any) -> dict[str, Any]:
    return {
        "case_id": "cap-raise-003",
        "reviewed": False,
        "must_include": [{"id": "amount", "fact": "Raises $25.0 million", "figures": ["$25.0m"]}],
        "must_not_include": [],
        **changes,
    }


def test_facts_parse() -> None:
    facts = Facts.model_validate(_data())
    assert facts.must_include[0].figures == ["$25.0m"]


def test_facts_need_something_to_include() -> None:
    with pytest.raises(ValidationError):
        Facts.model_validate(_data(must_include=[]))


def test_fact_ids_are_unique() -> None:
    fact = {"id": "amount", "fact": "x", "figures": []}
    with pytest.raises(ValidationError, match="amount"):
        Facts.model_validate(_data(must_include=[fact, fact]))
