"""The queue of summaries waiting for the online judge: two columns on ``documents``.

``judge_after``: null means nothing to do, else the time from which the summary may be graded.
``judge_attempts``: how often that was tried. ``documents.save_success`` sets both with the
summary, and ``documents.claim_next`` resets them. Every time comes from the database clock.
"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import Connection, Row, func, select, text, update

from pdfsum.db.schema import DocStatus, documents


class JudgeClaim(NamedTuple):
    """One summary to grade. ``attempt``, ``completed_at`` and ``trace_id`` tell later whether
    the row still holds this summary and this claim."""

    id: UUID
    attempt: int
    completed_at: datetime
    trace_id: str | None
    file_path: Path
    summary_json: dict[str, Any]
    asx_id: str
    original_name: str
    content_sha256: str


# Counting the attempt and moving ``judge_after`` forward happen before the model call, so a
# crash counts, and no other worker takes the row while the call runs.
_CLAIM = text(
    """
    WITH next AS (
        SELECT id FROM documents
        WHERE status = 'success' AND judge_after <= now() AND judge_attempts < :max_attempts
        ORDER BY judge_after, id
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    UPDATE documents d
    SET judge_attempts = d.judge_attempts + 1,
        judge_after = now() + make_interval(secs => :lock_seconds)
    FROM next
    WHERE d.id = next.id
    RETURNING d.id, d.judge_attempts, d.completed_at, d.langfuse_trace_id, d.file_path,
              d.summary_json, d.asx_announcement_id, d.original_name, d.content_sha256
    """
)

_USED_UP = text(
    """
    UPDATE documents SET judge_after = NULL
    WHERE id IN (
        SELECT id FROM documents
        WHERE status = 'success' AND judge_after <= now() AND judge_attempts >= :max_attempts
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id
    """
)


def claim_for_judging(
    conn: Connection, lock_seconds: float, max_attempts: int
) -> JudgeClaim | None:
    """Take the summary that has been due longest. Commit before calling the model."""
    row = conn.execute(_CLAIM, {"lock_seconds": lock_seconds, "max_attempts": max_attempts}).first()
    if row is None:
        return None
    return JudgeClaim(
        row.id,
        row.judge_attempts,
        row.completed_at,
        row.langfuse_trace_id,
        Path(row.file_path),
        row.summary_json,
        row.asx_announcement_id or "",
        row.original_name,
        row.content_sha256,
    )


def close_used_up(conn: Connection, max_attempts: int) -> list[UUID]:
    """Close the rows whose last attempt never reported back (the worker died). Returns them."""
    return list(conn.execute(_USED_UP, {"max_attempts": max_attempts}).scalars())


def lock_claimed(conn: Connection, claim: JudgeClaim) -> Row[Any, Any] | None:
    """Lock the row, if it still holds this summary and this claim. None if anything changed."""
    return conn.execute(
        select(documents.c.review_state, documents.c.review_reasons)
        .where(
            documents.c.id == claim.id,
            documents.c.status == DocStatus.success,
            documents.c.completed_at == claim.completed_at,
            documents.c.langfuse_trace_id.is_not_distinct_from(claim.trace_id),
            documents.c.judge_attempts == claim.attempt,
            documents.c.judge_after.is_not(None),
        )
        .with_for_update()
    ).first()


def close(conn: Connection, doc_id: UUID) -> None:
    """Graded, or given up: nothing more to do. Call it under ``lock_claimed``."""
    conn.execute(update(documents).where(documents.c.id == doc_id).values(judge_after=None))


def try_again(conn: Connection, doc_id: UUID, delay: timedelta) -> None:
    """The attempt failed: the next one is due after ``delay``. Call it under ``lock_claimed``."""
    conn.execute(
        update(documents).where(documents.c.id == doc_id).values(judge_after=func.now() + delay)
    )


def give_back(conn: Connection, claim: JudgeClaim) -> None:
    """The attempt was never made: it does not count, and the summary is due now. Call it under
    ``lock_claimed``."""
    conn.execute(
        update(documents)
        .where(documents.c.id == claim.id)
        .values(judge_after=func.now(), judge_attempts=claim.attempt - 1)
    )
