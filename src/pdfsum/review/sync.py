"""Held summaries into the Langfuse review queue, and the reviewers' decisions back.

Postgres decides what is published. Langfuse is only asked, and every answer is checked again
inside ``apply_decision``'s row lock. The worker calls ``queue`` after it saved a document and
``run`` every ``REVIEW_SYNC_SECONDS``. Neither raises.

What makes sure no decision is lost: ``run`` asks Langfuse for the scores on the traces of the
rows that are held *now*. There is no "since the last sync" to get wrong, so it does not matter
how long the worker was down or whose clock is off.

One pass is limited: each call to Langfuse waits a few seconds at most, no new call starts after
``HALF_PASS_SECONDS`` in either half, and an outage ends the pass at its first call.
"""

import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any, get_args
from uuid import UUID

import structlog
from sqlalchemy import Connection, Engine, func, or_, select

from pdfsum.db import documents as repo
from pdfsum.db.schema import DocStatus, ReviewState, documents
from pdfsum.review.service import CLI_SCORE_PREFIX, REVIEW_SCORE, Decision, apply_decision
from pdfsum.tracing.tracer import ReviewScore, Tracer

log = structlog.get_logger()

HALF_PASS_SECONDS = 5.0
"""Reading decisions and filling the queue each stop starting new calls after this long."""
TRACES_PER_READ = 50
READS_PER_PASS = 4
"""With more held rows than fit in one pass, the next pass goes on where this one stopped."""
ADDS_PER_PASS = 100
CLOCK_MARGIN = timedelta(days=1)
"""Allowed difference between Langfuse's clocks (a reviewer's browser included) and ours."""
QUEUE_RETRY_AFTER = timedelta(seconds=30)
"""A row saved more recently is left alone: its first add may still be on its way."""

_ADVISORY_LOCK = 0x7064667372766965  # any fixed number; "pdfsrvie" in ASCII
_MAX_REMEMBERED = 10_000

_HELD = (
    documents.c.status == DocStatus.success,
    documents.c.review_state == ReviewState.pending_review,
)
_STARTED = func.coalesce(documents.c.started_at, documents.c.created_at)
_COMPLETED = func.coalesce(documents.c.completed_at, documents.c.created_at)

type _Key = tuple[str, datetime]


def _key(score: ReviewScore) -> _Key:
    """One version of one score: an edit keeps the id and moves ``updated_at``."""
    return score.score_id, score.updated_at


def _reviewer(score: ReviewScore) -> str:
    return f"Langfuse user {score.author}" if score.author else "Langfuse API"


class ReviewSync:
    def __init__(
        self, engine: Engine, tracer: Tracer, keep_going: Callable[[], bool] = lambda: True
    ) -> None:
        """``keep_going`` is called before every call to Langfuse. The worker beats its
        heartbeat there, and returns False once it has been told to stop."""
        self._engine = engine
        self._tracer = tracer
        self._keep_going = keep_going
        self._turn = 0
        # What was already logged or refused, so that a pass a minute does not fill the log.
        self._logged: set[_Key] = set()
        self._refused: set[_Key] = set()
        self._no_trace: set[UUID] = set()

    def queue(self, document_id: UUID) -> None:
        """Put a document that was just saved in the review queue, if it is held."""
        if not self._tracer.enabled:
            return
        try:
            with self._engine.connect() as conn:
                row = conn.execute(
                    select(documents.c.id, documents.c.langfuse_trace_id).where(
                        documents.c.id == document_id,
                        documents.c.review_queued_at.is_(None),
                        *_HELD,
                    )
                ).first()
            if row is None:
                return
            if row.langfuse_trace_id is None:
                self._log_no_trace([row.id])
            elif self._tracer.add_to_review_queue(row.langfuse_trace_id):
                self._mark_queued(row)
        except Exception as exc:
            _failed("queue", exc, document_id=str(document_id))

    def run(self) -> int:
        """One pass. Returns the number of decisions applied."""
        if not self._tracer.enabled:
            return 0
        applied = 0
        try:
            # One worker at a time, else two could add the same row to the queue.
            with self._engine.begin() as lock:
                if not lock.execute(
                    select(func.pg_try_advisory_xact_lock(_ADVISORY_LOCK))
                ).scalar_one():
                    return 0
                reachable = True
                try:
                    applied, reachable = self._read_decisions()
                except Exception as exc:
                    _failed("decisions", exc)
                if reachable:
                    self._fill_queue()
        except Exception as exc:
            _failed("pass", exc)
        return applied

    def _until(self) -> Callable[[], bool]:
        """Whether another call may start in this half of the pass."""
        deadline = time.monotonic() + HALF_PASS_SECONDS
        return lambda: time.monotonic() < deadline and self._keep_going()

    # --- decisions ---

    def _read_decisions(self) -> tuple[int, bool]:
        """(decisions applied, whether Langfuse answered)."""
        with self._engine.connect() as conn:
            held = conn.execute(
                select(documents.c.id, documents.c.langfuse_trace_id, _STARTED.label("started"))
                .where(documents.c.langfuse_trace_id.is_not(None), *_HELD)
                .order_by(_STARTED, documents.c.id)
            ).all()
        if not held:
            return 0, True
        may_call = self._until()
        applied = 0
        for rows in self._this_turn(held):
            if not may_call():
                return applied, True
            by_trace = {row.langfuse_trace_id: row.id for row in rows}
            scores = self._tracer.review_decisions(list(by_trace))
            if scores is None:  # not all of them were read, so the newest may be missing
                return applied, False
            applied += self._apply(by_trace, scores)
        if may_call():
            # Only to tell people about decisions that count for nothing; see _log_others.
            oldest: datetime = held[0].started
            self._log_others(self._tracer.review_decisions_since(oldest - CLOCK_MARGIN))
        return applied, True

    def _this_turn(self, held: Sequence[Any]) -> list[Sequence[Any]]:
        chunks = [held[i : i + TRACES_PER_READ] for i in range(0, len(held), TRACES_PER_READ)]
        start = self._turn % len(chunks)
        self._turn = start + min(READS_PER_PASS, len(chunks))
        return (chunks[start:] + chunks[:start])[:READS_PER_PASS]

    def _apply(self, by_trace: Mapping[str, UUID], scores: Sequence[ReviewScore]) -> int:
        """Apply the newest valid decision of each trace."""
        newest: dict[str, ReviewScore] = {}
        for score in sorted(
            scores, key=lambda s: (s.decided_at, s.updated_at, s.score_id), reverse=True
        ):
            if not self._is_decision(score):
                continue
            if score.trace_id not in by_trace:
                self._ignore(score, "unknown_trace")
            elif score.trace_id in newest:
                self._ignore(score, "superseded")
            else:
                newest[score.trace_id] = score
        applied = 0
        for trace_id, score in newest.items():
            if _key(score) in self._refused:
                continue
            decision: Decision = score.value  # type: ignore[assignment]  # _is_decision checked
            try:
                with self._engine.begin() as conn:
                    done = apply_decision(
                        conn,
                        by_trace[trace_id],
                        decision,
                        _reviewer(score),
                        score.comment,
                        score.score_id,
                        score.decided_at,
                        expected_trace_id=trace_id,
                    )
            except Exception as exc:  # tried again on the next pass
                _failed("apply", exc, score_id=score.score_id, trace_id=trace_id)
                continue
            if done:
                applied += 1
            else:
                # Every reason for a refusal is final for this version of the score.
                _remember(self._refused, _key(score))
        return applied

    def _is_decision(self, score: ReviewScore) -> bool:
        if score.score_id.startswith(CLI_SCORE_PREFIX):
            return False  # `pdfsum review` already applied it
        if score.name != REVIEW_SCORE:
            self._ignore(score, "other_name")
        elif score.value not in get_args(Decision):
            self._ignore(score, "invalid_value")
        else:
            return True
        return False

    def _log_others(self, scores: Sequence[ReviewScore]) -> None:
        """Log recent decisions on traces that are not held: too late, or on an old summary.

        Nothing is applied from here.
        """
        scores = [s for s in scores if _key(s) not in self._logged]
        if not scores:
            return
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(
                    documents.c.langfuse_trace_id,
                    documents.c.review_state,
                    documents.c.review_decision_score_id,
                    documents.c.reviewed_at,
                ).where(
                    or_(
                        documents.c.langfuse_trace_id.in_({s.trace_id for s in scores}),
                        documents.c.review_decision_score_id.in_({s.score_id for s in scores}),
                    )
                )
            ).all()
        states = {row.langfuse_trace_id: row.review_state for row in rows}
        used = {row.review_decision_score_id: row.reviewed_at for row in rows}
        for score in scores:
            state = states.get(score.trace_id)
            if state == ReviewState.pending_review:
                continue  # its own read deals with it
            if score.score_id in used:
                at = used[score.score_id]
                if at is None or score.decided_at <= at:
                    continue  # this is the decision that was applied
            if self._is_decision(score):
                self._ignore(score, "unknown_trace" if state is None else "already_decided")

    def _ignore(self, score: ReviewScore, reason: str) -> None:
        if _key(score) in self._logged:
            return
        _remember(self._logged, _key(score))
        log.warning(
            "review_score_ignored",
            reason=reason,
            score_id=score.score_id,
            trace_id=score.trace_id,
            name=score.name,
            value=score.value,
            by=_reviewer(score),
        )

    # --- the queue ---

    def _fill_queue(self) -> None:
        """Add held rows that are not in the queue yet: the first add failed or never ran."""
        try:
            with self._engine.connect() as conn:
                rows, no_trace = self._not_queued(conn)
            self._log_no_trace(no_trace)
            may_call = self._until()
            if not rows or not may_call():
                return
            # An earlier add may have worked although its answer was lost, and Langfuse would
            # accept the same trace twice. So look first; if that fails, wait for the next pass.
            present = self._tracer.queued_traces(min(r.started for r in rows) - CLOCK_MARGIN)
            if present is None:
                return
            for row in rows:
                if row.langfuse_trace_id not in present:
                    if not may_call():
                        return
                    if not self._tracer.add_to_review_queue(row.langfuse_trace_id):
                        continue
                self._mark_queued(row)
        except Exception as exc:
            _failed("queue", exc)

    @staticmethod
    def _not_queued(conn: Connection) -> tuple[Sequence[Any], list[UUID]]:
        """(rows to add, oldest first; ids of rows that have no trace)."""
        waiting = (documents.c.review_queued_at.is_(None), *_HELD)
        rows = conn.execute(
            select(documents.c.id, documents.c.langfuse_trace_id, _STARTED.label("started"))
            .where(
                documents.c.langfuse_trace_id.is_not(None),
                func.now() - _COMPLETED > QUEUE_RETRY_AFTER,
                *waiting,
            )
            .order_by(_COMPLETED, documents.c.id)
            .limit(ADDS_PER_PASS)
        ).all()
        no_trace = conn.execute(
            select(documents.c.id).where(documents.c.langfuse_trace_id.is_(None), *waiting)
        ).scalars()
        return rows, list(no_trace)

    def _mark_queued(self, row: Any) -> None:
        with self._engine.begin() as conn:
            repo.mark_review_queued(conn, row.id, row.langfuse_trace_id)
        log.info("review_queued", document_id=str(row.id), trace_id=row.langfuse_trace_id)

    def _log_no_trace(self, ids: Sequence[UUID]) -> None:
        for document_id in ids:
            if document_id not in self._no_trace:
                self._no_trace.add(document_id)
                log.warning(
                    "review_not_queued",
                    document_id=str(document_id),
                    reason="no_trace",
                    hint="Review it with `pdfsum review`.",
                )


def _remember(keys: set[_Key], key: _Key) -> None:
    if len(keys) >= _MAX_REMEMBERED:
        keys.clear()  # the worst that follows is one repeated log line each
    keys.add(key)


def _failed(step: str, exc: Exception, **extra: Any) -> None:
    with suppress(Exception):
        log.warning("review_sync_failed", step=step, error=f"{type(exc).__name__}: {exc}", **extra)
