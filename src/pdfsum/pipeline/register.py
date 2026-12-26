"""Register: decide what a new file is, record it, and file it away."""

import enum
import uuid
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Connection, Row
from sqlalchemy.exc import IntegrityError

from pdfsum.config import Settings
from pdfsum.db import documents as repo
from pdfsum.db.schema import DocStatus
from pdfsum.pipeline.files import (
    OtherContent,
    SourceNotRemoved,
    move_into,
    remove_copy,
    sha256_file,
)
from pdfsum.pipeline.ids import parse_announcement_id

log = structlog.get_logger()

# A lost race re-reads the table once and then sees the winner's row. A few tries is plenty.
_MAX_TRIES = 3


class _LostRace(Exception):
    """Another worker changed the row we were about to use. Decide again."""


class RegisterOutcome(enum.StrEnum):
    ALREADY_REGISTERED = "already_registered"
    NEW = "new"
    DUPLICATE = "duplicate"
    RETRY_RESET = "retry_reset"
    NO_ID = "no_id"
    AMBIGUOUS_ID = "ambiguous_id"
    ID_CONFLICT = "id_conflict"


def _lookup(
    conn: Connection, asx_id: str, sha: str
) -> tuple[Row[Any] | None, Row[Any] | None, Row[Any] | None]:
    """What the table holds for this ID and this content: (by ID, live by hash, failed by hash)."""
    return (
        repo.find_by_asx_id(conn, asx_id),
        repo.find_live_by_hash(conn, sha),
        repo.find_failed_by_hash(conn, sha),
    )


def register_file(conn: Connection, path: Path, settings: Settings) -> tuple[RegisterOutcome, UUID]:
    """Record a new file and, if its journey is over, move it.

    Every file gets a row, so none can vanish silently. The caller passes a
    connection with no transaction open; this function commits its own.

    Order: write the row (with the file's final path) and commit, then move the
    file. The database is therefore updated first. If the process dies between
    the two steps, the row exists and names where the file will be, while the
    file is still in ``input/``; the startup reconcile (Task 1.7) finishes that
    move by finding the file in ``input/`` by name and SHA-256. The other order
    (move, then commit) could leave a file with no row at all, which nothing
    could trace back. A failed move puts ``file_path`` back to the real location.
    """
    sha = sha256_file(path)
    parsed = parse_announcement_id(path.name, settings.asx_id_pattern)
    for _ in range(_MAX_TRIES):
        try:
            with conn.begin():
                outcome, document_id, target, old_path = _decide(
                    conn, path, sha, parsed.asx_id, parsed.reason, settings
                )
        except (IntegrityError, _LostRace):
            # Another worker got there first (inserted the ID, or reset the failed row).
            # Decide again, now that its row is visible.
            continue
        break
    else:
        raise RuntimeError(f"could not register {path.name}: kept losing races")

    moved_to: Path | None = None
    if target is not None:
        try:
            moved_to = move_into(path, target, document_id, sha)
        except SourceNotRemoved:
            # Copied, but the old file stays. Its row names it, so the scan does not take it for
            # a new one; ``retry_moves`` reports it and tries the delete again.
            _restore_path(conn, document_id, path)
        except OtherContent:
            # Replaced since it was hashed. The new file stays for the next scan.
            log.error("document_file_missing", document_id=str(document_id), file_path=str(path))
        except OSError:
            _restore_path(conn, document_id, path)
            raise
    # The old failed copy goes only if it is one: the row may name a path in input/ where a
    # different PDF is by now. The new file, now recorded as pending, must hold the content too.
    if old_path is not None and old_path != path:
        try:
            removed, error = remove_copy(old_path, path, sha), "it holds another PDF"
        except OSError as exc:
            removed, error = False, str(exc)
        if not removed:
            log.warning(
                "old_copy_kept", document_id=str(document_id), file=str(old_path), error=error
            )
    if outcome is RegisterOutcome.ALREADY_REGISTERED:
        return outcome, document_id
    log.info(
        "registered",
        outcome=outcome.value,
        document_id=str(document_id),
        file=path.name,
        moved_to=str(moved_to) if moved_to is not None else None,
        asx_announcement_id=parsed.asx_id,
        reason=parsed.reason,
    )
    return outcome, document_id


def _decide(
    conn: Connection,
    path: Path,
    sha: str,
    asx_id: str | None,
    reason: str | None,
    settings: Settings,
) -> tuple[RegisterOutcome, UUID, Path | None, Path | None]:
    """Write the row.

    Returns (outcome, id, folder to move the file into or None, old file to delete).
    """
    # One worker at a time per content. This settles identical bytes dropped under
    # different IDs, which no unique index covers. Released when the transaction ends.
    repo.lock_content(conn, sha)
    for known in repo.find_by_file_path(conn, path):
        # Already registered (a NEW or RETRY_RESET file stays in input/ and is seen
        # again on the next scan). Do nothing: no row, no move. A finished row with other
        # content is another document whose own file is gone: this file is new.
        # So is the PDF of a row that failed because it was gone: that row is retried.
        if known.status not in repo.TERMINAL or (
            known.content_sha256 == sha and not repo.waits_for_drop(known)
        ):
            return RegisterOutcome.ALREADY_REGISTERED, known.id, None, None
    new_id = uuid.uuid4()

    def put(
        status: DocStatus,
        folder: Path | None,
        *,
        id_value: str | None = None,
        error: str | None = None,
        duplicate_of: UUID | None = None,
    ) -> None:
        file_path = folder / f"{new_id}_{path.name}" if folder is not None else path
        repo.insert_document(
            conn,
            document_id=new_id,
            asx_id=id_value,
            path=path,
            file_path=file_path,
            sha=sha,
            status=status,
            last_error=error,
            duplicate_of=duplicate_of,
        )

    if asx_id is None:
        outcome = (
            RegisterOutcome.AMBIGUOUS_ID
            if reason == "ambiguous_announcement_id"
            else RegisterOutcome.NO_ID
        )
        put(DocStatus.failed, settings.failed_dir, error=reason)
        return outcome, new_id, settings.failed_dir, None

    by_id, live, failed = _lookup(conn, asx_id, sha)
    if by_id is not None and by_id.content_sha256 != sha:
        # The ID is taken by a different document. Row ID is NULL (the unique
        # index keeps the ID for the existing row); the existing row is untouched.
        put(DocStatus.failed, settings.failed_dir, error=f"{repo.ID_CONFLICT}: {asx_id}")
        return RegisterOutcome.ID_CONFLICT, new_id, settings.failed_dir, None
    if live is not None:
        # It keeps its own ID, so the website finds the summary under that one too. NULL if a row
        # with this content holds the ID already (unique index): the original or a duplicate.
        put(
            DocStatus.duplicate,
            settings.processed_dir,
            id_value=asx_id if by_id is None else None,
            duplicate_of=live.id,
        )
        return RegisterOutcome.DUPLICATE, new_id, settings.processed_dir, None
    if by_id is not None and by_id.status == DocStatus.failed:
        failed = by_id  # same ID, same content, failed: reuse that row
    elif by_id is not None:
        # A duplicate has the ID, and its original has failed: do the original again. That keeps
        # its own ID; if it has none, it takes this one over.
        if failed is not None and failed.asx_announcement_id is not None:
            asx_id = failed.asx_announcement_id
        else:
            repo.release_id(conn, by_id.id)
    if failed is not None:
        if not repo.reset_failed_to_pending(conn, document_id=failed.id, asx_id=asx_id, path=path):
            raise _LostRace
        return RegisterOutcome.RETRY_RESET, failed.id, None, Path(failed.file_path)
    put(DocStatus.pending, None, id_value=asx_id)
    return RegisterOutcome.NEW, new_id, None, None


def _restore_path(conn: Connection, document_id: UUID, path: Path) -> None:
    """The move failed: make file_path say where the file really is."""
    try:
        with conn.begin():
            repo.set_file_path(conn, document_id, path)
    except Exception:
        log.error("could not restore file_path", document_id=str(document_id), exc_info=True)
