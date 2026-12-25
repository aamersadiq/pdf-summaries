"""`pdfsum eval sync-dataset`: the test set as a Langfuse dataset, one item per case.

Git and the manifest are the record; the dataset is a mirror. Only what changed is sent
(every write makes a new dataset version), and the PDFs are never sent.

Items are upserted on their id, which Langfuse keeps unique per project (SDK
``dataset_items.create``). The dataset's name in the id keeps it clear of other datasets.
"""

import itertools
from collections.abc import Collection, Iterator, Mapping, Sequence
from typing import Any, NamedTuple

from langfuse.api import DatasetItem, DatasetStatus, LangfuseAPI, NotFoundError
from langfuse.api.core.request_options import RequestOptions

from pdfsum.evals.cases import EvalCase, Facts

DATASET = "asx-summaries-eval"
_MANAGED_BY = "pdfsum"
_PAGE = 100
_OPTIONS: RequestOptions = {"max_retries": 0, "timeout_in_seconds": 15}
"""A time limit for every call. No retries: running the command again is safe."""


class SyncReport(NamedTuple):
    """Case ids by what happened to their item."""

    created: list[str]
    updated: list[str]
    unchanged: list[str]
    archived: list[str]
    skipped: list[str]
    """Cases without an answer key: nothing was sent for them."""


def item_id(case_id: str) -> str:
    return f"{DATASET}-{case_id}"


def sync_dataset(
    api: LangfuseAPI,
    cases: Sequence[EvalCase],
    facts: Mapping[str, Facts],
    *,
    keep: Collection[str] = (),
) -> SyncReport:
    """Make the dataset match ``cases`` (the whole manifest) and their ``facts``.

    An item of ours is archived when its case has left the manifest or has no answer key; it is
    active again once both are back. The items of ``keep`` (case_ids whose answer key is there
    but invalid) are left as they are. Items that someone else made are never touched.
    """
    _ensure_dataset(api)
    existing = {item.id: item for item in _items(api)}
    report = SyncReport([], [], [], [], [])
    for case in cases:
        answer = facts.get(case.case_id)
        if answer is None:
            report.skipped.append(case.case_id)
            continue
        wanted: dict[str, Any] = {
            "input": {
                "case_id": case.case_id,
                "filename": case.filename,
                "sha256": case.sha256,
                "pages": case.pages,
            },
            "expected_output": answer.model_dump(),
            "metadata": {
                "managed_by": _MANAGED_BY,
                "case_id": case.case_id,
                "kind": case.kind,
                "reviewed": answer.reviewed,
            },
            "status": DatasetStatus.ACTIVE,
        }
        item = existing.get(item_id(case.case_id))
        if item is not None and all(getattr(item, k) == v for k, v in wanted.items()):
            report.unchanged.append(case.case_id)
            continue
        _write(api, item_id(case.case_id), wanted)
        (report.created if item is None else report.updated).append(case.case_id)

    listed = {case.case_id for case in cases}
    current = {item_id(case_id) for case_id in listed & {*facts, *keep}}
    for key, item in existing.items():
        case_id = _our_case_id(item)
        if case_id is None or key in current or item.status == DatasetStatus.ARCHIVED:
            continue
        _write(
            api,
            key,
            {
                "input": item.input,
                "expected_output": item.expected_output,
                "metadata": item.metadata,
                "status": DatasetStatus.ARCHIVED,
            },
        )
        report.archived.append(case_id)
    return report


def _our_case_id(item: DatasetItem) -> str | None:
    metadata = item.metadata
    if not isinstance(metadata, dict) or metadata.get("managed_by") != _MANAGED_BY:
        return None
    case_id = metadata.get("case_id")
    if not isinstance(case_id, str) or item.id != item_id(case_id):
        return None
    return case_id


def _ensure_dataset(api: LangfuseAPI) -> None:
    try:
        api.datasets.get(DATASET, request_options=_OPTIONS)
    except NotFoundError:
        api.datasets.create(
            name=DATASET,
            description="The offline test set. Written by `pdfsum eval sync-dataset`.",
            request_options=_OPTIONS,
        )


def _items(api: LangfuseAPI) -> Iterator[DatasetItem]:
    for page in itertools.count(1):
        found = api.dataset_items.list(
            dataset_name=DATASET, page=page, limit=_PAGE, request_options=_OPTIONS
        )
        yield from found.data
        if page >= found.meta.total_pages:
            return


def _write(api: LangfuseAPI, key: str, fields: Mapping[str, Any]) -> None:
    api.dataset_items.create(dataset_name=DATASET, id=key, request_options=_OPTIONS, **fields)
