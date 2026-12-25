"""Held summaries into the Langfuse review queue, and the reviewers' decisions back.

Postgres decides what is published. Langfuse is only asked, and every answer is checked again
inside ``apply_decision``'s row lock. The worker calls ``queue`` after it saved a document and
``run`` every ``REVIEW_SYNC_SECONDS``. Neither raises.

What makes sure no decision is lost: ``run`` asks Langfuse for the scores on the traces of the
rows that are held *now*. There is no "since the last sync" to get wrong, so it does not matter
how long the worker was down or whose clock is off.

One pass is limited: each call to Langfuse waits a few seconds at most, no new call starts after
``HALF_PASS_SECONDS`` in either half, and a half ends at its first failed read. The next pass
goes on behind the read that failed, so one bad group never keeps the others waiting.
"""

import time
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from typing import Any, get_args
from uuid import UUID

import structlog
from sqlalchemy import Connection, Engine, func, or_, select

from pdfsum.db import documents as repo
from pdfsum.db.schema import DocStatus, ReviewState, documents
from pdfsum.limits import SETTLE_SECONDS
from pdfsum.review.service import REVIEW_SCORE, Decision, apply_decision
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
QUEUE_RETRY_AFTER = timedelta(seconds=SETTLE_SECONDS)
"""A row saved more recently is left alone: its first add may still be on its way."""

ADVISORY_LOCK = 0x7064667372766965
"""Any fixed number would do; this is "pdfsrvie" in ASCII."""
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
        self,
        engine: Engine,
        tracer: Tracer,
        keep_going: Callable[[], bool] = lambda: True,
        *,
        accept_api_scores: bool = False,
    ) -> None:
        """``keep_going`` is called before every call to Langfuse in ``run``. The worker beats
        its heartbeat there, and returns False once it has been told to stop.

        ``accept_api_scores`` is for the live test, which cannot click in the web page. With it,
        a script could publish a summary, so nothing else may set it.
        """
        self._engine = engine
        self._tracer = tracer
        self._keep_going = keep_going
        self._sources = {"ANNOTATION", "API"} if accept_api_scores else {"ANNOTATION"}
        self._turn = 0
        self._failed_adds: set[str] = set()
        # What was already logged or refused, so that a pass a minute does not fill the log.
        self._logged: set[_Key] = set()
        self._too_early: set[_Key] = set()
        self._refused: set[_Key] = set()
        self._conflicts: set[frozenset[_Key]] = set()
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
            with self._only_worker() as alone:
                if not alone:
                    return 0
                try:
                    applied = self._read_decisions()
                except Exception as exc:
                    _failed("decisions", exc)
                self._fill_queue()
        except Exception as exc:
            _failed("pass", exc)
        return applied

    @contextmanager
    def _only_worker(self) -> Iterator[bool]:
        """One worker at a time, else two could add the same row to the queue.

        The lock belongs to a database session, not a transaction, so none is open while we
        wait for Langfuse. The connection is taken out of the pool and closed at the end: even
        if the unlock fails, nothing can go on holding the lock.
        """
        with self._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.detach()
            alone = bool(
                conn.execute(select(func.pg_try_advisory_lock(ADVISORY_LOCK))).scalar_one()
            )
            try:
                yield alone
            finally:
                if alone:
                    with suppress(Exception):
                        conn.execute(select(func.pg_advisory_unlock(ADVISORY_LOCK)))

    def _may_call(self, deadline: float, step: str) -> bool:
        """Whether another call may start in this half of the pass."""
        if not self._keep_going():
            return False
        if time.monotonic() < deadline:
            return True
        log.warning("review_sync_out_of_time", step=step, hint="The next pass goes on from here.")
        return False

    # --- decisions ---

    def _read_decisions(self) -> int:
        """Returns the number of decisions applied."""
        with self._engine.connect() as conn:
            held = conn.execute(
                select(
                    documents.c.id,
                    documents.c.langfuse_trace_id,
                    documents.c.held_at,
                    _STARTED.label("started"),
                )
                .where(documents.c.langfuse_trace_id.is_not(None), *_HELD)
                .order_by(_STARTED, documents.c.id)
            ).all()
        if not held:
            return 0
        deadline = time.monotonic() + HALF_PASS_SECONDS
        applied = 0
        for rows in self._this_turn(held):
            if not self._may_call(deadline, "decisions"):
                return applied
            self._turn += 1  # also when it fails: the next pass starts with the group behind it
            by_trace = {row.langfuse_trace_id: row for row in rows}
            scores = self._tracer.review_decisions(list(by_trace))
            if scores is None:  # not all of them were read, so one that disagrees may be missing
                return applied
            applied += self._apply(by_trace, scores)
        if self._keep_going() and time.monotonic() < deadline:
            # Only to tell people about decisions that count for nothing; see _log_others.
            oldest: datetime = held[0].started
            self._log_others(self._tracer.review_decisions_since(oldest - CLOCK_MARGIN))
        return applied

    def _this_turn(self, held: Sequence[Any]) -> list[Sequence[Any]]:
        chunks = [held[i : i + TRACES_PER_READ] for i in range(0, len(held), TRACES_PER_READ)]
        self._turn %= len(chunks)
        return (chunks[self._turn :] + chunks[: self._turn])[:READS_PER_PASS]

    def _apply(self, by_trace: Mapping[str, Any], scores: Sequence[ReviewScore]) -> int:
        """Apply what the reviewers decided, at most one decision for each trace."""
        # One entry for each score, its newest version. A Langfuse that is set to skip its
        # de-duplication (ours is not) can list an edited score twice.
        newest = {s.score_id: s for s in sorted(scores, key=lambda s: s.updated_at)}
        groups: dict[str, list[ReviewScore]] = {}
        for found in newest.values():
            if not self._is_reviewers(found):
                continue
            if found.trace_id in by_trace:
                groups.setdefault(found.trace_id, []).append(found)
            else:
                self._ignore(found, "unknown_trace")
        applied = 0
        for trace_id, group in groups.items():
            row = by_trace[trace_id]
            score = self._decide(row.id, trace_id, group, row.held_at)
            if score is None or _key(score) in self._refused:
                continue
            decision: Decision = score.value  # type: ignore[assignment]  # _decide checked
            try:
                with self._engine.begin() as conn:
                    done = apply_decision(
                        conn,
                        row.id,
                        decision,
                        _reviewer(score),
                        score.comment,
                        score.score_id,
                        score.updated_at,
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

    def _decide(
        self,
        document_id: UUID,
        trace_id: str,
        group: Sequence[ReviewScore],
        held_at: datetime | None,
    ) -> ReviewScore | None:
        """The score to apply, if any.

        An approve publishes, so it counts only when no other score disagrees, an unreadable one
        included, whichever is newer. Otherwise the summary stays held until people sort it out.
        Reject and rerun publish nothing: the newest wins, and reject wins a tie.

        A score from before the hold is never applied. All it can still do is disagree with an
        approve, which keeps the summary held. An edit after the hold makes it a new decision.
        """
        current = [s for s in group if held_at is None or s.updated_at >= held_at]
        for score in group:
            if score not in current and _key(score) not in self._too_early:
                # Its own memory: the score may have been logged before, for another reason.
                _remember(self._too_early, _key(score))
                self._log_ignored(score, "decided_before_hold")
        approved = any(score.value == "approve" for score in current)
        if approved and len({score.value for score in group}) > 1:
            conflict = frozenset(_key(score) for score in group)
            if conflict not in self._conflicts:
                _remember(self._conflicts, conflict)
                log.warning(
                    "review_decisions_conflict",
                    document_id=str(document_id),
                    trace_id=trace_id,
                    values=[score.value for score in group],
                    score_ids=[score.score_id for score in group],
                    by=[_reviewer(score) for score in group],
                    hint="Still held. Change or delete a score in Langfuse, or use "
                    "`pdfsum review`.",
                )
            return None
        valid = [score for score in current if self._is_valid(score)]
        if not valid:
            return None
        newest = max(valid, key=lambda s: (s.updated_at, s.value == "reject", s.score_id))
        for score in valid:
            if score is not newest:
                self._ignore(score, "superseded")
        return newest

    def _is_reviewers(self, score: ReviewScore) -> bool:
        """Whether a person gave this score in Langfuse's web page, on the trace as a whole.

        The review queue's page writes exactly that: source ANNOTATION, the type of the score
        config (categorical), and no step. Scripts, judges, `pdfsum review` and scores on one
        step do not decide anything.
        """
        if score.name != REVIEW_SCORE:
            self._ignore(score, "other_name")
        elif (
            score.source not in self._sources
            or score.data_type != "CATEGORICAL"
            or score.subject != "trace"
        ):
            self._ignore(score, "not_a_reviewers_score")
        else:
            return True
        return False

    def _is_valid(self, score: ReviewScore) -> bool:
        if score.value in get_args(Decision):
            return True
        self._ignore(score, "invalid_value")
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
                if at is None or score.updated_at <= at:
                    continue  # this is the decision that was applied
            if self._is_reviewers(score) and self._is_valid(score):
                self._ignore(score, "unknown_trace" if state is None else "already_decided")

    def _ignore(self, score: ReviewScore, reason: str) -> None:
        if _key(score) in self._logged:
            return
        _remember(self._logged, _key(score))
        self._log_ignored(score, reason)

    @staticmethod
    def _log_ignored(score: ReviewScore, reason: str) -> None:
        log.warning(
            "review_score_ignored",
            reason=reason,
            score_id=score.score_id,
            trace_id=score.trace_id,
            name=score.name,
            value=score.value,
            source=score.source,
            data_type=score.data_type,
            subject=score.subject,
            by=_reviewer(score),
        )

    # --- the queue ---

    def _fill_queue(self) -> None:
        """Add held rows that are not in the queue yet: the first add failed or never ran."""
        try:
            with self._engine.connect() as conn:
                rows, no_trace = self._not_queued(conn)
            self._log_no_trace(no_trace)
            deadline = time.monotonic() + HALF_PASS_SECONDS
            if not rows or not self._may_call(deadline, "queue"):
                return
            # An earlier add may have worked although its answer was lost, and Langfuse would
            # accept the same trace twice. So look first; if that fails, wait for the next pass.
            present = self._tracer.queued_traces(min(r.started for r in rows) - CLOCK_MARGIN)
            if present is None:
                return
            for row in rows:
                if row.langfuse_trace_id not in present:
                    if not self._may_call(deadline, "queue"):
                        return
                    if not self._tracer.add_to_review_queue(row.langfuse_trace_id):
                        self._failed_adds.add(row.langfuse_trace_id)
                        continue
                self._mark_queued(row)
        except Exception as exc:
            _failed("queue", exc)

    def _not_queued(self, conn: Connection) -> tuple[Sequence[Any], list[UUID]]:
        """(rows to add, oldest first but those that failed before last; ids without a trace)."""
        waiting = (documents.c.review_queued_at.is_(None), *_HELD)
        rows = conn.execute(
            select(documents.c.id, documents.c.langfuse_trace_id, _STARTED.label("started"))
            .where(
                documents.c.langfuse_trace_id.is_not(None),
                func.now() - _COMPLETED > QUEUE_RETRY_AFTER,
                *waiting,
            )
            .order_by(_COMPLETED, documents.c.id)
        ).all()
        self._failed_adds &= {row.langfuse_trace_id for row in rows}
        rows = sorted(rows, key=lambda row: row.langfuse_trace_id in self._failed_adds)
        no_trace = conn.execute(
            select(documents.c.id).where(documents.c.langfuse_trace_id.is_(None), *waiting)
        ).scalars()
        return rows[:ADDS_PER_PASS], list(no_trace)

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


def _remember[K: Hashable](keys: set[K], key: K) -> None:
    if len(keys) >= _MAX_REMEMBERED:
        keys.clear()  # the worst that follows is one repeated log line each
    keys.add(key)


def _failed(step: str, exc: Exception, **extra: Any) -> None:
    with suppress(Exception):
        log.warning("review_sync_failed", step=step, error=f"{type(exc).__name__}: {exc}", **extra)
