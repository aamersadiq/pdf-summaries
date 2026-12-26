"""``eval_runs`` rows, and the ``eval_results`` rows of their cases (`pdfsum eval`).

A run's row is written when it starts and completed when it ends. Until then ``finished_at`` and
``passed`` are null, so a run that was cut off can never be taken for one that passed.
"""

import itertools
from collections.abc import Callable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import Connection, Row, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from pdfsum.db.schema import eval_results, eval_runs
from pdfsum.evals.gate import GATE_PROVIDER, NOT_RUN, CaseResult

_KIND = "offline"
NO_SUCH_RUN = "No eval run has that id. `pdfsum eval runs` lists them."
ERROR = "error"
"""The ``check_name`` of the row that says why a case was not fully measured."""
SUMMARY = "summary"
"""The ``check_name`` of the row that keeps a case's summary. It is no result."""
CHECKS = ("format", "numbers", "tone")
"""The automatic checks, by ``check_name``."""
RESCORED_FROM = "rescored_from"
"""In ``aggregate_scores`` of a re-score: the id of the run it was made from."""


class ResultRow(NamedTuple):
    """One measured value of a case, or its summary."""

    check_name: str
    score: float | Decimal | None
    passed: bool | None
    details: dict[str, Any]


def start_run(
    conn: Connection, base_name: str, taken: Callable[[str], bool], **values: Any
) -> tuple[UUID, str]:
    """Insert the row of a run that begins now, under a name no other run has.

    The name is ``base_name``, or ``base_name-2`` and so on if it is in use, in the database or
    for ``taken`` (the report files). Two runs that start together get different names.
    """
    for number in itertools.count(1):
        name = base_name if number == 1 else f"{base_name}-{number}"
        if taken(name):
            continue
        run_id = conn.execute(
            pg_insert(eval_runs)
            .values(kind=_KIND, run_name=name, **values)
            .on_conflict_do_nothing(index_elements=["run_name"])
            .returning(eval_runs.c.id)
        ).scalar_one_or_none()
        if run_id is not None:
            return run_id, name
    raise AssertionError("unreachable")  # pragma: no cover


def save_case(conn: Connection, run_id: UUID, case_id: str, rows: Sequence[ResultRow]) -> None:
    if rows:
        conn.execute(
            insert(eval_results),
            [{"eval_run_id": run_id, "test_case_id": case_id, **row._asdict()} for row in rows],
        )


def finish_run(
    conn: Connection,
    run_id: UUID,
    *,
    passed: bool,
    reasons: list[str],
    aggregate_scores: dict[str, Any],
) -> None:
    """Complete the row. Doing it twice changes nothing."""
    conn.execute(
        update(eval_runs)
        .where(eval_runs.c.id == run_id, eval_runs.c.finished_at.is_(None))
        .values(
            finished_at=func.now(),
            passed=passed,
            reasons=reasons,
            aggregate_scores=aggregate_scores,
        )
    )


def save_report_path(conn: Connection, run_id: UUID, path: str) -> None:
    conn.execute(update(eval_runs).where(eval_runs.c.id == run_id).values(report_path=path))


def find_run(conn: Connection, run_id: UUID) -> Row[Any] | None:
    return conn.execute(
        select(eval_runs).where(eval_runs.c.id == run_id, eval_runs.c.kind == _KIND)
    ).one_or_none()


def saved_rows(conn: Connection, run_id: UUID) -> dict[str, list[ResultRow]]:
    """Every row of a run, by case."""
    found: dict[str, list[ResultRow]] = {}
    for row in conn.execute(select(eval_results).where(eval_results.c.eval_run_id == run_id)):
        found.setdefault(row.test_case_id, []).append(
            ResultRow(row.check_name, row.score, row.passed, row.details)
        )
    return found


def case_results(conn: Connection, run: Row[Any]) -> list[CaseResult]:
    """A run's results as they were measured, read back from its rows."""
    found: dict[str, dict[str, ResultRow]] = {}
    for case_id, saved in saved_rows(conn, run.id).items():
        if measured := {row.check_name: row for row in saved if row.check_name != SUMMARY}:
            found[case_id] = measured
    reviewed = {case["case_id"]: case["reviewed"] for case in run.cases}

    results = []
    for case_id, rows in found.items():
        statuses = {
            name: rows[name].details["status"] if name in rows else NOT_RUN for name in CHECKS
        }
        scores = {name: rows[name].score for name in ("faithfulness", "coverage") if name in rows}
        hits = rows.get("must_not_include_hits")
        results.append(
            CaseResult(
                case_id=case_id,
                reviewed=reviewed.get(case_id, False),
                **statuses,
                faithfulness=scores.get("faithfulness"),
                coverage=scores.get("coverage"),
                must_not_include_hits=0 if hits is None else len(hits.details["hits"]),
                error=rows[ERROR].details["reason"] if ERROR in rows else None,
            )
        )
    return results


def baseline(conn: Connection) -> Row[Any] | None:
    """The run that was accepted last."""
    return conn.execute(
        select(eval_runs)
        .where(
            eval_runs.c.kind == _KIND,
            eval_runs.c.accepted_at.is_not(None),
            eval_runs.c.passed.is_(True),
            eval_runs.c.provider == GATE_PROVIDER,
        )
        .order_by(eval_runs.c.accepted_at.desc())
        .limit(1)
    ).one_or_none()


def latest_runs(conn: Connection, limit: int) -> Sequence[Row[Any]]:
    return conn.execute(
        select(eval_runs)
        .where(eval_runs.c.kind == _KIND)
        .order_by(eval_runs.c.started_at.desc())
        .limit(limit)
    ).all()


class Acceptance(NamedTuple):
    problem: str | None
    """Why the run cannot be accepted."""
    already: tuple[str, datetime] | None = None
    """Who had accepted it, and when. Nothing was changed then."""


def accept_run(conn: Connection, run_id: UUID, by: str) -> Acceptance:
    """Make a passed run the baseline. The row is locked, so two people cannot both do it."""
    run = conn.execute(
        select(eval_runs)
        .where(eval_runs.c.id == run_id, eval_runs.c.kind == _KIND)
        .with_for_update()
    ).one_or_none()
    if run is None:
        return Acceptance(NO_SUCH_RUN)
    if run.finished_at is None:
        return Acceptance(f"{run.run_name} did not finish, so there is nothing to accept.")
    if run.provider != GATE_PROVIDER:
        return Acceptance(
            f"{run.run_name} was a trial run with {run.provider}. Only Claude runs count."
        )
    if run.passed is not True:
        return Acceptance(f"{run.run_name} did not pass, so it cannot become the baseline.")
    if run.accepted_at is not None:
        return Acceptance(None, (run.accepted_by, run.accepted_at))
    # clock_timestamp: now() is when the transaction began, before any wait for the lock.
    conn.execute(
        update(eval_runs)
        .where(eval_runs.c.id == run_id)
        .values(accepted_by=by, accepted_at=func.clock_timestamp())
    )
    return Acceptance(None)
