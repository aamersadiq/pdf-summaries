"""Document repository: register, claim, and the success and failure transitions."""

import os
from collections.abc import Collection, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast
from uuid import UUID

import structlog
from sqlalchemy import Connection, Row, case, desc, func, insert, select, text, true, update
from sqlalchemy.exc import IntegrityError

from pdfsum.db.schema import DocStatus, ReviewState, documents
from pdfsum.limits import SETTLE_SECONDS

_SUCCESS_SHA_INDEX = "uq_documents_content_sha256_success"
LOCK_EXPIRED = "lock_expired"

log = structlog.get_logger()

_LIVE = (DocStatus.success, DocStatus.pending, DocStatus.processing)
# A row whose journey is over: its file belongs in processed/ or failed/.
TERMINAL = (DocStatus.success, DocStatus.failed, DocStatus.duplicate)
# ``last_error`` of a row whose own PDF was not there when it was needed.
FILE_MISSING = "file_missing"
FILE_CHANGED = "file_changed"  # another PDF was at its path; ": <the ID it gave up>", what to do

# Start of ``last_error`` when the model provider was the trouble, not the document.
LLM_UNAVAILABLE = "llm_unavailable"  # it cannot be used at all: the attempt is not counted
LLM_BUSY = "llm_busy"

# ``last_error`` of a row whose PDF cannot be opened; ": <the ID it gave up>".
DAMAGED = ("corrupt", "no_pages", "encrypted")
# ``last_error`` of a row whose ID belonged to another document; ": <that ID>".
ID_CONFLICT = "announcement_id_conflict"


def damaged_id(row: Row[Any]) -> str | None:
    """The announcement ID that a failed row gave up because its PDF cannot be opened
    (damaged, or locked with a password)."""
    if row.status != DocStatus.failed or row.asx_announcement_id is not None:
        return None
    reason, _, asx_id = (row.last_error or "").partition(": ")
    return asx_id or None if reason in DAMAGED else None


def waits_for_drop(row: Row[Any]) -> bool:
    """True for a row that failed because its PDF was gone or swapped. If that PDF turns up in
    ``input/`` again, it is a new drop to retry, not a file to put away."""
    return row.status == DocStatus.failed and (row.last_error or "").startswith(
        (FILE_MISSING, FILE_CHANGED)
    )


def find_by_file_path(conn: Connection, file_path: Path) -> list[Row[Any]]:
    """The rows that name this path, oldest first.

    Two can: a finished row whose own file is gone, and the new document that took its path.
    """
    return list(
        conn.execute(
            select(documents)
            .where(documents.c.file_path == str(file_path))
            .order_by(documents.c.created_at, documents.c.id)
        )
    )


def lock_content(conn: Connection, sha: str) -> None:
    """Hold a transaction-long lock for this content, so only one worker decides at a time."""
    conn.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(sha, 0))))


def find_by_asx_id(conn: Connection, asx_id: str) -> Row[Any] | None:
    return conn.execute(select(documents).where(documents.c.asx_announcement_id == asx_id)).first()


def find_live_by_hash(conn: Connection, sha: str) -> Row[Any] | None:
    """A success, pending or processing row with this content. A success row wins."""
    rows: Sequence[Row[Any]] = conn.execute(
        select(documents)
        .where(documents.c.content_sha256 == sha, documents.c.status.in_(_LIVE))
        .order_by(desc(documents.c.status == DocStatus.success), desc(documents.c.created_at))
    ).all()
    return rows[0] if rows else None


def find_failed_by_hash(conn: Connection, sha: str) -> Row[Any] | None:
    """The most recent failed row with this content."""
    return conn.execute(
        select(documents)
        .where(documents.c.content_sha256 == sha, documents.c.status == DocStatus.failed)
        .order_by(desc(documents.c.created_at))
    ).first()


def insert_document(
    conn: Connection,
    *,
    document_id: UUID,
    asx_id: str | None,
    path: Path,
    file_path: Path,
    sha: str,
    status: DocStatus,
    last_error: str | None = None,
    duplicate_of: UUID | None = None,
) -> None:
    """Insert one row. ``file_path`` is where the file will be once the register is done."""
    conn.execute(
        insert(documents).values(
            id=document_id,
            asx_announcement_id=asx_id,
            original_name=path.name,
            file_path=str(file_path),
            content_sha256=sha,
            status=status,
            last_error=last_error,
            duplicate_of=duplicate_of,
        )
    )


def reset_failed_to_pending(
    conn: Connection, *, document_id: UUID, asx_id: str, path: Path
) -> bool:
    """Put a failed row back to pending, pointing at the new file.

    Returns False if the row is no longer failed (another worker got there first).
    """
    result = conn.execute(
        update(documents)
        .where(documents.c.id == document_id, documents.c.status == DocStatus.failed)
        .values(
            status=DocStatus.pending,
            attempts=0,
            asx_announcement_id=asx_id,
            original_name=path.name,
            file_path=str(path),
            last_error=None,
            locked_until=None,
            started_at=None,
            completed_at=None,
            needs_review=False,
            review_reasons=[],
            review_state=ReviewState.not_needed,
            reviewed_by=None,
            reviewed_at=None,
            review_note=None,
            review_decision_score_id=None,
        )
    )
    return result.rowcount == 1


def release_id(conn: Connection, document_id: UUID) -> None:
    """Take the announcement ID off a row, so that another row can have it."""
    conn.execute(
        update(documents).where(documents.c.id == document_id).values(asx_announcement_id=None)
    )


def release_duplicate_ids(conn: Connection, document_id: UUID) -> list[str]:
    """The duplicates of a row that gave up its ID hold the same useless bytes: they give up
    theirs. Returns those IDs."""
    held = (
        documents.c.duplicate_of == document_id,
        documents.c.status == DocStatus.duplicate,
        documents.c.asx_announcement_id.is_not(None),
    )
    ids = list(
        conn.execute(
            select(documents.c.asx_announcement_id).where(*held).with_for_update()
        ).scalars()
    )
    conn.execute(update(documents).where(*held).values(asx_announcement_id=None))
    return ids


def refused_for_id(conn: Connection, asx_ids: Collection[str]) -> list[Row[Any]]:
    """The failed rows that were refused because another document had one of these IDs."""
    errors = [f"{ID_CONFLICT}: {asx_id}" for asx_id in asx_ids]
    return list(
        conn.execute(
            select(documents)
            .where(documents.c.status == DocStatus.failed, documents.c.last_error.in_(errors))
            .order_by(documents.c.created_at, documents.c.id)
        )
    )


def set_file_path(conn: Connection, document_id: UUID, file_path: Path) -> None:
    conn.execute(
        update(documents).where(documents.c.id == document_id).values(file_path=str(file_path))
    )


class LostClaim(Exception):
    """The row is not ``processing`` any more (another worker reclaimed it)."""


class DuplicateSuccess(Exception):
    """Another row with the same content already has a summary (status ``success``)."""


class Claimed(NamedTuple):
    id: UUID
    file_path: Path
    asx_id: str
    attempts: int
    page_count: int | None
    # What registration and the claim stored, for the trace.
    original_name: str = ""
    content_sha256: str = ""
    registered_at: datetime | None = None
    locked_until: datetime | None = None


# Step 1: a lock that expired on a row already at the attempt cap means the worker died
# (or ran past the TTL) on every try. Fail the row; never hand it out again.
# In both steps a missing lock time counts as run out. No code writes one, but such a row
# would otherwise stay ``processing`` for ever.
_FAIL_EXHAUSTED = text(
    """
    UPDATE documents
    SET status = 'failed', last_error = :err, locked_until = NULL, completed_at = now()
    WHERE status = 'processing' AND (locked_until IS NULL OR locked_until < now())
      AND attempts >= :max_attempts
    RETURNING id
    """
)

# Step 2: pick a claimable row, skipping rows other workers hold, and take it.
# The lock time comes from the database clock so several workers agree on it.
_CLAIM = text(
    """
    WITH next AS (
        SELECT id FROM documents
        WHERE (status = 'pending'
               OR (status = 'processing' AND (locked_until IS NULL OR locked_until < now())))
          AND NOT (id = ANY(CAST(:exclude AS uuid[])))
          AND (CAST(:only AS uuid) IS NULL OR id = CAST(:only AS uuid))
        ORDER BY created_at, id
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    UPDATE documents d
    SET status = 'processing',
        locked_until = now() + make_interval(secs => :ttl),
        attempts = d.attempts + 1,
        started_at = now(),
        langfuse_trace_id = NULL,
        review_queued_at = NULL,
        held_at = NULL,
        judge_after = NULL,
        judge_attempts = 0,
        last_error = CASE WHEN d.status = 'processing' THEN :err ELSE d.last_error END
    FROM next
    WHERE d.id = next.id
    RETURNING d.id, d.file_path, d.asx_announcement_id, d.attempts, d.page_count,
              d.original_name, d.content_sha256, d.created_at, d.locked_until
    """
)


def claim_next(
    conn: Connection,
    lock_ttl_seconds: int,
    max_attempts: int,
    *,
    exclude: Collection[UUID] = (),
    only: UUID | None = None,
) -> Claimed | None:
    """Claim one ``pending`` row, or a ``processing`` row whose lock has expired or is missing.

    ``exclude`` skips rows (the worker passes the rows it already handled in this tick, so
    a transient failure waits for the next tick instead of using up every attempt at once).
    ``only`` claims that row or nothing (``pdfsum process``).

    A claimable row with no announcement ID should not exist. If one turns up, it is
    failed for good (``missing_announcement_id``) and the next row is tried.

    A ``processing`` row whose lock expired and which has used ``max_attempts`` is failed
    (``lock_expired``) and not returned. A reclaim below the cap also records ``lock_expired``.
    A claim clears ``langfuse_trace_id``, ``review_queued_at`` and ``held_at``: the last
    attempt's trace and hold say nothing about this one. It also ends the judging of the
    old summary (``judge_after``).
    ``Claimed.attempts`` is the fencing token: pass it to ``save_success`` and
    ``record_failed_attempt``.
    """
    for dead in conn.execute(_FAIL_EXHAUSTED, {"err": LOCK_EXPIRED, "max_attempts": max_attempts}):
        log.warning("document_lock_expired_failed", document_id=str(dead.id))
    while True:
        params = {
            "ttl": lock_ttl_seconds,
            "err": LOCK_EXPIRED,
            "exclude": [str(doc_id) for doc_id in exclude],
            "only": str(only) if only is not None else None,
        }
        row = conn.execute(_CLAIM, params).first()
        if row is None:
            return None
        if row.asx_announcement_id is None:
            log.warning("document_missing_announcement_id", document_id=str(row.id))
            record_failed_attempt(
                conn, row.id, "missing_announcement_id", 1, True, claimed_attempts=row.attempts
            )
            continue
        return Claimed(
            row.id,
            Path(row.file_path),
            row.asx_announcement_id,
            row.attempts,
            row.page_count,
            row.original_name,
            row.content_sha256,
            row.created_at,
            row.locked_until,
        )


def set_trace_id(conn: Connection, doc_id: UUID, trace_id: str, *, claimed_attempts: int) -> bool:
    """Point the row at this attempt's Langfuse trace.

    Fenced like ``save_success``: returns False (and changes nothing) if the row is not
    ``processing`` or was reclaimed, so a late worker never overwrites the new owner's trace.
    """
    result = conn.execute(
        update(documents)
        .where(
            documents.c.id == doc_id,
            documents.c.status == DocStatus.processing,
            documents.c.attempts == claimed_attempts,
        )
        .values(langfuse_trace_id=trace_id)
    )
    return result.rowcount == 1


def mark_review_queued(conn: Connection, doc_id: UUID, trace_id: str) -> None:
    """Record that this trace is in the Langfuse review queue, if it is still the row's trace."""
    conn.execute(
        update(documents)
        .where(documents.c.id == doc_id, documents.c.langfuse_trace_id == trace_id)
        .values(review_queued_at=func.now())
    )


def _in_seconds(seconds: int) -> Any:
    return func.now() + func.make_interval(0, 0, 0, 0, 0, 0, seconds)


def save_success(
    conn: Connection,
    doc_id: UUID,
    *,
    claimed_attempts: int,
    summary_json: dict[str, Any],
    summary_markdown: str,
    announcement_type: str,
    page_count: int,
    model: str,
    prompt_version: str,
    review_state: str,
    review_reasons: list[dict[str, Any]],
    judge: bool = False,
) -> None:
    """Record a finished summary. ``judge``: the online judge is to grade it (``judging.py``).

    ``claimed_attempts`` is ``Claimed.attempts``. If the row was reclaimed since (attempts
    differ) or is not ``processing``, raises ``LostClaim`` and changes nothing.
    Raises ``DuplicateSuccess`` if another success has the same content.
    This also keeps a person's approve or reject safe: only a held ``success`` row can get one.
    """
    state = ReviewState(review_state)
    try:
        with conn.begin_nested():  # a savepoint, so the caller's transaction survives
            result = conn.execute(
                update(documents)
                .where(
                    documents.c.id == doc_id,
                    documents.c.status == DocStatus.processing,
                    documents.c.attempts == claimed_attempts,
                )
                .values(
                    status=DocStatus.success,
                    summary_json=summary_json,
                    summary_markdown=summary_markdown,
                    announcement_type=announcement_type,
                    page_count=page_count,
                    model=model,
                    prompt_version=prompt_version,
                    review_state=state,
                    needs_review=state is ReviewState.pending_review,
                    review_reasons=review_reasons,
                    held_at=func.clock_timestamp() if state is ReviewState.pending_review else None,
                    # A new summary has no reviewer: clear the old decision's reviewer fields
                    # (set before a rerun). review_decision_score_id stays on purpose: the
                    # Langfuse sync needs it to recognise a decision it already applied.
                    reviewed_by=None,
                    reviewed_at=None,
                    review_note=None,
                    judge_after=_in_seconds(SETTLE_SECONDS) if judge else None,
                    judge_attempts=0,
                    last_error=None,
                    locked_until=None,
                    completed_at=func.now(),
                )
            )
    except IntegrityError as exc:
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == _SUCCESS_SHA_INDEX:
            raise DuplicateSuccess(str(doc_id)) from exc
        raise
    if result.rowcount != 1:
        raise LostClaim(str(doc_id))


def renew_lock(conn: Connection, doc_id: UUID, claimed_attempts: int, ttl_seconds: int) -> bool:
    """Push the lock of a row this worker still owns to ``now() + ttl_seconds``.

    Fenced like ``save_success``: returns False (and changes nothing) if the row is not
    ``processing`` or its ``attempts`` differ from ``claimed_attempts``, that is, another
    worker reclaimed it after the lock ran out.
    """
    result = conn.execute(
        update(documents)
        .where(
            documents.c.id == doc_id,
            documents.c.status == DocStatus.processing,
            documents.c.attempts == claimed_attempts,
        )
        .values(locked_until=_in_seconds(ttl_seconds))
    )
    return result.rowcount == 1


def record_failed_attempt(
    conn: Connection,
    doc_id: UUID,
    error: str,
    max_attempts: int,
    permanent: bool,
    *,
    claimed_attempts: int,
    release_id: bool = False,
) -> Literal["pending", "failed"]:
    """Record a failed attempt. Returns the new status.

    ``failed`` if permanent or the attempts have reached ``max_attempts``, else ``pending``
    (the row will be claimed again). ``release_id`` gives up the announcement ID if the status
    is ``failed``, so another document can have it. For ``failed``, ``completed_at`` is the
    time it failed. Raises ``LostClaim`` if the row is not ``processing`` or its ``attempts``
    differ from
    ``claimed_attempts`` (it was reclaimed); the row is unchanged.
    """
    final = true() if permanent else documents.c.attempts >= max_attempts
    new_status = case((final, DocStatus.failed.value), else_=DocStatus.pending.value).cast(
        documents.c.status.type
    )
    result = conn.execute(
        update(documents)
        .where(
            documents.c.id == doc_id,
            documents.c.status == DocStatus.processing,
            documents.c.attempts == claimed_attempts,
        )
        .values(
            status=new_status,
            last_error=error,
            locked_until=None,
            completed_at=case((final, func.now()), else_=None),
            **(
                {"asx_announcement_id": case((final, None), else_=documents.c.asx_announcement_id)}
                if release_id
                else {}
            ),
        )
        .returning(documents.c.status)
    )
    row = result.first()
    if row is None:
        raise LostClaim(str(doc_id))
    status: Literal["pending", "failed"] = "failed" if row.status == DocStatus.failed else "pending"
    return status


def give_back(
    conn: Connection, doc_id: UUID, *, claimed_attempts: int, error: str | None = None
) -> None:
    """The attempt does not count: the worker had to stop before it was over, or the provider
    cannot be used at all.

    ``pending`` again, as if the attempt had never been made. ``error`` goes into ``last_error``;
    without one that stays as it is. Fenced like ``save_success``: raises ``LostClaim`` if the
    row was reclaimed.

    The next claim gets the same attempt number, so the fence no longer keeps this claim's own
    writes out. Call it when nothing of the attempt is running any more, and write nothing after.
    """
    result = conn.execute(
        update(documents)
        .where(
            documents.c.id == doc_id,
            documents.c.status == DocStatus.processing,
            documents.c.attempts == claimed_attempts,
        )
        .values(
            status=DocStatus.pending,
            attempts=claimed_attempts - 1,
            locked_until=None,
            **({"last_error": error} if error is not None else {}),
        )
    )
    if result.rowcount != 1:
        raise LostClaim(str(doc_id))


def mark_duplicate_of_success(
    conn: Connection,
    doc_id: UUID,
    *,
    claimed_attempts: int,
    duplicate_of: UUID,
    file_path: Path,
) -> None:
    """A claimed row turned out to have the same content as a ``success`` row.

    Sets ``duplicate`` (pointing at that row) and the file's final path in ``processed/``.
    The announcement ID is kept: it names this announcement, and no other row holds it.
    Fenced like ``save_success``: raises ``LostClaim`` if the row was reclaimed.
    """
    result = conn.execute(
        update(documents)
        .where(
            documents.c.id == doc_id,
            documents.c.status == DocStatus.processing,
            documents.c.attempts == claimed_attempts,
        )
        .values(
            status=DocStatus.duplicate,
            duplicate_of=duplicate_of,
            file_path=str(file_path),
            last_error=None,
            locked_until=None,
            completed_at=func.now(),
        )
    )
    if result.rowcount != 1:
        raise LostClaim(str(doc_id))


def reset_for_retry(conn: Connection, doc_id: UUID, *, asx_id: str | None = None) -> bool:
    """``pdfsum retry``: put a ``failed`` row back to ``pending`` with ``attempts=0``.

    The file stays where it is (usually ``failed/``) and is read from there. ``asx_id`` is an
    announcement ID to take back (``damaged_id``); if another row has it by now, the unique
    index raises ``IntegrityError``. Returns False if the row is not ``failed``.
    """
    result = conn.execute(
        update(documents)
        .where(documents.c.id == doc_id, documents.c.status == DocStatus.failed)
        .values(
            status=DocStatus.pending,
            attempts=0,
            last_error=None,
            locked_until=None,
            started_at=None,
            completed_at=None,
            **({"asx_announcement_id": asx_id} if asx_id is not None else {}),
        )
    )
    return result.rowcount == 1


def find_by_id(conn: Connection, doc_id: UUID) -> Row[Any] | None:
    return conn.execute(select(documents).where(documents.c.id == doc_id)).first()


def _in_folder(folder: Path) -> Any:
    return documents.c.file_path.startswith(str(folder) + os.sep, autoescape=True)


def terminal_rows_in_folder(conn: Connection, folder: Path) -> list[Row[Any]]:
    """Finished rows (success, failed, duplicate) whose file is still directly in ``folder``."""
    rows = conn.execute(
        select(documents)
        .where(documents.c.status.in_(TERMINAL), _in_folder(folder))
        .order_by(documents.c.created_at, documents.c.id)
    ).all()
    return [r for r in rows if Path(r.file_path).parent == folder]


def file_paths_in_folder(conn: Connection, folder: Path) -> set[str]:
    """Every recorded ``file_path`` directly in ``folder``."""
    paths = conn.execute(select(documents.c.file_path).where(_in_folder(folder))).scalars()
    return {p for p in paths if Path(p).parent == folder}


def terminal_rows_by_name(conn: Connection, name: str) -> list[Row[Any]]:
    """Finished rows for a file with this original name, oldest first."""
    return list(
        conn.execute(
            select(documents)
            .where(documents.c.original_name == name, documents.c.status.in_(TERMINAL))
            .order_by(documents.c.created_at, documents.c.id)
        ).all()
    )


def all_file_rows(conn: Connection) -> list[Row[Any]]:
    """id, original_name, file_path, content_sha256 and status of every row."""
    rows = conn.execute(
        select(
            documents.c.id,
            documents.c.original_name,
            documents.c.file_path,
            documents.c.content_sha256,
            documents.c.status,
        ).order_by(documents.c.created_at, documents.c.id)
    ).all()
    return cast(list[Row[Any]], list(rows))
