"""Document repository: register, claim, and the success and failure transitions."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy import Connection, Row, case, desc, func, insert, literal, select, text, update
from sqlalchemy.exc import IntegrityError

from pdfsum.db.schema import DocStatus, ReviewState, documents

_SUCCESS_SHA_INDEX = "uq_documents_content_sha256_success"

_LIVE = (DocStatus.success, DocStatus.pending, DocStatus.processing)


def find_by_file_path(conn: Connection, file_path: Path) -> Row[Any] | None:
    return conn.execute(select(documents).where(documents.c.file_path == str(file_path))).first()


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
            review_state=ReviewState.not_needed,
            reviewed_by=None,
            reviewed_at=None,
            review_note=None,
            review_decision_score_id=None,
        )
    )
    return result.rowcount == 1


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


# One statement: pick a claimable row, skipping rows other workers hold, and take it.
# The lock time comes from the database clock so several workers agree on it.
_CLAIM = text(
    """
    WITH next AS (
        SELECT id FROM documents
        WHERE status = 'pending' OR (status = 'processing' AND locked_until < now())
        ORDER BY created_at, id
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    UPDATE documents d
    SET status = 'processing',
        locked_until = now() + make_interval(secs => :ttl),
        attempts = d.attempts + 1,
        started_at = now()
    FROM next
    WHERE d.id = next.id
    RETURNING d.id, d.file_path, d.asx_announcement_id, d.attempts, d.page_count
    """
)


def claim_next(conn: Connection, lock_ttl_seconds: int) -> Claimed | None:
    """Claim one ``pending`` row, or a ``processing`` row whose lock has expired.

    A claimable row with no announcement ID should not exist. If one turns up, it is
    failed for good (``missing_announcement_id``) and the next row is tried.
    """
    while True:
        row = conn.execute(_CLAIM, {"ttl": lock_ttl_seconds}).first()
        if row is None:
            return None
        if row.asx_announcement_id is None:
            record_failed_attempt(conn, row.id, "missing_announcement_id", 1, True)
            continue
        return Claimed(
            row.id, Path(row.file_path), row.asx_announcement_id, row.attempts, row.page_count
        )


def save_success(
    conn: Connection,
    doc_id: UUID,
    *,
    summary_json: dict[str, Any],
    summary_markdown: str,
    announcement_type: str,
    page_count: int,
    model: str,
    prompt_version: str,
    review_state: str,
    review_reasons: list[dict[str, Any]],
) -> None:
    """Record a finished summary. Raises ``LostClaim`` or ``DuplicateSuccess``."""
    state = ReviewState(review_state)
    try:
        with conn.begin_nested():  # a savepoint, so the caller's transaction survives
            result = conn.execute(
                update(documents)
                .where(documents.c.id == doc_id, documents.c.status == DocStatus.processing)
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


def record_failed_attempt(
    conn: Connection, doc_id: UUID, error: str, max_attempts: int, permanent: bool
) -> Literal["pending", "failed"]:
    """Record a failed attempt. Returns the new status.

    ``failed`` if permanent or the attempts have reached ``max_attempts``, else ``pending``
    (the row will be claimed again). Raises ``LostClaim`` if the row is not ``processing``.
    """
    new_status = (
        literal(DocStatus.failed, documents.c.status.type)
        if permanent
        else case(
            (documents.c.attempts >= max_attempts, DocStatus.failed.value),
            else_=DocStatus.pending.value,
        ).cast(documents.c.status.type)
    )
    result = conn.execute(
        update(documents)
        .where(documents.c.id == doc_id, documents.c.status == DocStatus.processing)
        .values(status=new_status, last_error=error, locked_until=None)
        .returning(documents.c.status)
    )
    row = result.first()
    if row is None:
        raise LostClaim(str(doc_id))
    status: Literal["pending", "failed"] = "failed" if row.status == DocStatus.failed else "pending"
    return status
