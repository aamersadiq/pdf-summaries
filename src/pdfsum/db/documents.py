"""Document repository. The register part: look rows up and write the outcome."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, Row, desc, func, insert, select, update

from pdfsum.db.schema import DocStatus, documents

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
        )
    )
    return result.rowcount == 1


def set_file_path(conn: Connection, document_id: UUID, file_path: Path) -> None:
    conn.execute(
        update(documents).where(documents.c.id == document_id).values(file_path=str(file_path))
    )
