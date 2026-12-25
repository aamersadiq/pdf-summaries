"""Which cases a run shares with the last accepted run, and the measures of both on those.

Two runs are comparable only case by case: a case whose PDF or answer key has changed is another
question, and another judge gives other marks.
"""

from collections.abc import Sequence
from typing import Any, NamedTuple
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import Connection

from pdfsum.db import eval_runs as db
from pdfsum.evals.gate import CaseResult, RunAggregate, aggregate


class CaseKey(BaseModel):
    """What a case was when it was run (``eval_runs.cases``)."""

    case_id: str
    reviewed: bool
    pdf_sha256: str
    facts_sha256: str | None
    """None: the case had no answer key."""


class Judged(NamedTuple):
    """One run, as far as comparing needs it."""

    provider: str
    judge_model: str
    judge_prompt_version: str
    cases: Sequence[CaseKey]
    results: Sequence[CaseResult]


class Baseline(NamedTuple):
    run_id: UUID
    run_name: str
    run: Judged


class SharedCases(NamedTuple):
    """Both runs on their shared cases, or the reason there is nothing to compare."""

    note: str
    now: RunAggregate | None = None
    before: RunAggregate | None = None


def load_baseline(conn: Connection) -> Baseline | None:
    """The run accepted last, with its results."""
    row = db.baseline(conn)
    if row is None:
        return None
    cases: list[dict[str, Any]] = row.cases
    return Baseline(
        row.id,
        row.run_name,
        Judged(
            row.provider,
            row.judge_model,
            row.judge_prompt_version,
            [CaseKey.model_validate(case) for case in cases],
            db.case_results(conn, row),
        ),
    )


def _comparable(run: Judged) -> dict[str, CaseKey]:
    measured = {result.case_id for result in run.results if not result.broken}
    return {
        case.case_id: case
        for case in run.cases
        if case.reviewed and case.facts_sha256 is not None and case.case_id in measured
    }


def share_cases(run: Judged, baseline: Baseline | None) -> SharedCases:
    """Compare on the cases that are reviewed, measured and unchanged in both runs.

    A case this run could not measure is left out here; the gate already fails on it.
    """
    if baseline is None:
        return SharedCases("No run has been accepted yet, so there is nothing to compare with.")
    before = baseline.run
    if (run.judge_model, run.judge_prompt_version) != (
        before.judge_model,
        before.judge_prompt_version,
    ):
        return SharedCases(
            f"Not compared with {baseline.run_name}: the judge was another one then "
            f"({before.judge_model}, prompts {before.judge_prompt_version}; now "
            f"{run.judge_model}, prompts {run.judge_prompt_version}), so the marks do not mean "
            "the same."
        )
    then = _comparable(before)
    shared = {case_id for case_id, case in _comparable(run).items() if then.get(case_id) == case}
    if not shared:
        return SharedCases(
            f"Not compared with {baseline.run_name}: no case with a checked answer key is the "
            "same in both runs."
        )

    def measured(one: Judged) -> RunAggregate:
        return aggregate(
            [result for result in one.results if result.case_id in shared],
            provider=one.provider,
            cases_total=len(shared),
        )

    return SharedCases(
        f"Compared with {baseline.run_name} on the {len(shared)} case(s) whose PDF and answer key "
        "have not changed since.",
        measured(run),
        measured(before),
    )
