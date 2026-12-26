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

REMOVED = "removed from the test set"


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


class LeftOut(NamedTuple):
    """A case that counted in the last accepted run and is not compared."""

    case_id: str
    reason: str


class SharedCases(NamedTuple):
    """Both runs on their shared cases, or the reason there is nothing to compare."""

    note: str
    now: RunAggregate | None = None
    before: RunAggregate | None = None
    left_out: list[LeftOut] = []
    """What the comparison misses, so that a hard case cannot drop out unseen."""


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


def what_changed(then: CaseKey, now: CaseKey) -> list[str]:
    """How a case differs from what it was. Empty: it is the same question."""
    changes = []
    if now.pdf_sha256 != then.pdf_sha256:
        changes.append("its PDF has changed")
    if then.facts_sha256 is not None and now.facts_sha256 is None:
        return [*changes, "it no longer has an answer key"]
    if then.facts_sha256 is None and now.facts_sha256 is not None:
        return [*changes, "it has an answer key now"]
    if now.facts_sha256 != then.facts_sha256:
        changes.append("its answer key has changed")
    if now.reviewed != then.reviewed:
        still = "is marked as reviewed now" if now.reviewed else "is no longer marked as reviewed"
        changes.append(f"it {still}")
    return changes


def _left_out(run: Judged, before: dict[str, CaseKey]) -> list[LeftOut]:
    """The cases of the accepted run that are not the same, reviewed and measured in this one."""
    keys, comparable = {case.case_id: case for case in run.cases}, _comparable(run)
    missed = []
    for case_id, then in before.items():
        now = keys.get(case_id)
        reasons = [REMOVED] if now is None else what_changed(then, now)
        if not reasons and case_id not in comparable:
            reasons.append("it was not fully measured in this run")
        if reasons:
            missed.append(LeftOut(case_id, ", and ".join(reasons)))
    return missed


def share_cases(run: Judged, baseline: Baseline | None) -> SharedCases:
    """Compare on the cases that are reviewed, measured and unchanged in both runs.

    A case this run could not measure is left out here; the gate already fails on it.
    """
    if baseline is None:
        return SharedCases("No run has been accepted yet, so there is nothing to compare with.")
    before = baseline.run
    then = _comparable(before)
    left_out = _left_out(run, then)
    if (run.judge_model, run.judge_prompt_version) != (
        before.judge_model,
        before.judge_prompt_version,
    ):
        return SharedCases(
            f"Not compared with {baseline.run_name}: the judge was another one then "
            f"({before.judge_model}, prompts {before.judge_prompt_version}; now "
            f"{run.judge_model}, prompts {run.judge_prompt_version}), so the marks do not mean "
            "the same.",
            left_out=left_out,
        )
    shared = {case_id for case_id, case in _comparable(run).items() if then.get(case_id) == case}
    if not shared:
        return SharedCases(
            f"Not compared with {baseline.run_name}: no case with a checked answer key is the "
            "same in both runs.",
            left_out=left_out,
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
        left_out,
    )
