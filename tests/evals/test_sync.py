"""`eval sync-dataset`, against a fake Langfuse."""

from types import SimpleNamespace
from typing import Any, cast

import pytest
from langfuse.api import LangfuseAPI, NotFoundError

from pdfsum.evals.cases import EvalCase, FactItem, Facts
from pdfsum.evals.sync import DATASET, sync_dataset


class FakeLangfuse:
    """The dataset endpoints: items are upserted on their id."""

    def __init__(self) -> None:
        self.dataset_names: set[str] = set()
        self.items: dict[str, SimpleNamespace] = {}
        self.writes: list[str] = []
        self.options: list[Any] = []
        self.datasets = SimpleNamespace(get=self._get, create=self._create_dataset)
        self.dataset_items = SimpleNamespace(list=self._list, create=self._create_item)

    def _get(self, name: str, *, request_options: Any) -> None:
        self.options.append(request_options)
        if name not in self.dataset_names:
            raise NotFoundError(body="no such dataset")

    def _create_dataset(self, *, name: str, description: str, request_options: Any) -> None:
        self.options.append(request_options)
        self.dataset_names.add(name)

    def _list(self, *, dataset_name: str, page: int, limit: int, request_options: Any) -> Any:
        self.options.append(request_options)
        rows = list(self.items.values())
        pages = max(1, -(-len(rows) // 2))  # two to a page, to test paging
        return SimpleNamespace(
            data=rows[(page - 1) * 2 : page * 2], meta=SimpleNamespace(total_pages=pages)
        )

    def _create_item(self, *, request_options: Any, **fields: Any) -> None:
        self.options.append(request_options)
        assert fields.pop("dataset_name") == DATASET
        self.writes.append(fields["id"])
        self.items[fields["id"]] = SimpleNamespace(**fields)

    @property
    def api(self) -> LangfuseAPI:
        return cast(LangfuseAPI, self)


def _case(case_id: str) -> EvalCase:
    return EvalCase(
        case_id=case_id, filename=f"{case_id}.pdf", sha256="a" * 64, kind="results", pages=3
    )


def _facts(case_id: str, reviewed: bool = False, fact: str = "Profit up") -> Facts:
    return Facts(
        case_id=case_id,
        reviewed=reviewed,
        must_include=[FactItem(id="a", fact=fact, figures=[])],
        must_not_include=[],
    )


CASES = [_case(f"results-00{n}") for n in (1, 2, 3)]
FACTS = {c.case_id: _facts(c.case_id) for c in CASES}
ID_1 = f"{DATASET}-results-001"


def test_sync_dataset_upserts_by_case_id() -> None:
    fake = FakeLangfuse()
    first = sync_dataset(fake.api, CASES, FACTS)
    ids = sorted(fake.items)
    assert ids == [f"{DATASET}-{c.case_id}" for c in CASES]
    assert first.created == [c.case_id for c in CASES]
    item = fake.items[ID_1]
    assert item.input == {
        "case_id": "results-001",
        "filename": "results-001.pdf",
        "sha256": "a" * 64,
        "pages": 3,
    }
    assert item.expected_output == FACTS["results-001"].model_dump()
    assert item.metadata["reviewed"] is False
    assert item.status == "ACTIVE"

    fake.writes.clear()
    second = sync_dataset(fake.api, CASES, FACTS)
    assert fake.writes == [] and sorted(fake.items) == ids
    assert second.unchanged == [c.case_id for c in CASES]
    assert (second.created, second.updated, second.archived) == ([], [], [])


def test_only_what_changed_is_sent() -> None:
    fake = FakeLangfuse()
    sync_dataset(fake.api, CASES, FACTS)
    fake.writes.clear()
    changed = {**FACTS, "results-001": _facts("results-001", reviewed=True)}
    report = sync_dataset(fake.api, CASES, changed)
    assert fake.writes == [ID_1] and report.updated == ["results-001"]
    assert fake.items[ID_1].metadata["reviewed"] is True


def test_cases_without_facts_are_skipped_and_listed() -> None:
    fake = FakeLangfuse()
    report = sync_dataset(fake.api, CASES, {"results-002": FACTS["results-002"]})
    assert report.skipped == ["results-001", "results-003"]
    assert sorted(fake.items) == [f"{DATASET}-results-002"]


def test_an_item_whose_case_left_the_manifest_is_archived_only_if_ours() -> None:
    fake = FakeLangfuse()
    sync_dataset(fake.api, CASES, FACTS)
    for key, metadata in (("by-hand", None), (f"{DATASET}-made-up", {"note": "mine"})):
        fake.items[key] = SimpleNamespace(
            id=key, input={}, expected_output={}, metadata=metadata, status="ACTIVE"
        )
    fake.writes.clear()

    report = sync_dataset(fake.api, CASES[1:], FACTS)

    assert report.archived == ["results-001"] and fake.writes == [ID_1]
    archived = fake.items[ID_1]
    assert archived.status == "ARCHIVED"
    assert archived.expected_output == FACTS["results-001"].model_dump()
    assert fake.items["by-hand"].status == "ACTIVE"

    fake.writes.clear()
    assert sync_dataset(fake.api, CASES[1:], FACTS).archived == []
    assert fake.writes == []
    sync_dataset(fake.api, CASES, FACTS)  # the case comes back
    assert fake.items[ID_1].status == "ACTIVE"


def test_every_call_has_a_time_limit() -> None:
    fake = FakeLangfuse()
    sync_dataset(fake.api, CASES, FACTS)
    assert fake.options
    assert all(o["timeout_in_seconds"] > 0 and o["max_retries"] == 0 for o in fake.options)


def test_a_failure_is_raised() -> None:
    fake = FakeLangfuse()

    def down(**kwargs: Any) -> None:
        raise ConnectionError("down")

    fake.dataset_items = SimpleNamespace(list=down, create=down)
    with pytest.raises(ConnectionError):
        sync_dataset(fake.api, CASES, FACTS)


def test_a_case_that_lost_its_facts_is_archived_until_they_are_back() -> None:
    fake = FakeLangfuse()
    sync_dataset(fake.api, CASES, FACTS)
    fake.writes.clear()
    rest = {case_id: f for case_id, f in FACTS.items() if case_id != "results-001"}

    report = sync_dataset(fake.api, CASES, rest)

    assert report.archived == ["results-001"] and report.skipped == ["results-001"]
    assert fake.writes == [ID_1] and fake.items[ID_1].status == "ARCHIVED"
    assert sync_dataset(fake.api, CASES, rest).archived == []
    assert sync_dataset(fake.api, CASES, FACTS).updated == ["results-001"]
    assert fake.items[ID_1].status == "ACTIVE"


def test_a_case_whose_facts_are_invalid_is_left_as_it_was() -> None:
    fake = FakeLangfuse()
    sync_dataset(fake.api, CASES, FACTS)
    fake.writes.clear()
    rest = {case_id: f for case_id, f in FACTS.items() if case_id != "results-001"}
    report = sync_dataset(fake.api, CASES, rest, keep={"results-001"})
    assert report.archived == [] and fake.writes == []
