"""Keep every row's ``file_path`` true, and finish moves that a crash or an error interrupted.

The database is always updated before a file is moved (register, worker and this module all
follow that order). So a crash can leave a row that names a file's final place while the file
is still where it was, never a moved file with no row. ``reconcile_paths`` runs when the
worker starts, before the first scan, and repairs each such window
(plan Task 1.7, "Startup reconcile", cases (a) to (e)):

(a) The row names its final path in ``processed/`` or ``failed/`` but the file is still in
    ``input/`` (register or save committed, then the process died). The file is found by
    original name and SHA-256 and the move is finished. If several rows share both (two
    no-ID drops of the same file), the one whose file is missing is the one repaired.
    The same applies to a file saved from ``failed/`` (a retry): it is looked for there.
(c) A retry reset (``RETRY_RESET``) committed, but the old copy in ``failed/`` was not yet
    deleted. A ``failed/`` file that no row names is deleted only if its SHA-256 equals its
    row's content and that row's own file exists. Anything else is logged as an orphan and
    left alone.
(d) A move failed and the row was pointed back at the file in ``input/`` (a finished row in
    ``input/``). The move is retried here and on every tick; a failure is logged as an error.
    If the move failed because another process was copying the same file, that process
    finishes it and the next tick sets the row to the target.
    If the file was copied but cannot be deleted from ``input/``, the row stays there too, and
    only the delete is tried again.
(e) A hard crash during the copy fallback of ``move_into`` left a partial file at the
    target. The move refuses to overwrite it; the error names both paths and the source is
    left in place, with the row pointing at it. An operator removes the partial file, and
    the next tick finishes the move (see ARCHITECTURE.md §4 and the README).

A file belongs to a row only if its SHA-256 is the row's. A different PDF that has the name of
a finished row's lost file is a new document: the scan registers it.

Every function takes a connection with no transaction open and commits its own.
"""

import re
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Connection, Row

from pdfsum.config import Settings
from pdfsum.db import documents as repo
from pdfsum.db.schema import DocStatus
from pdfsum.pipeline.files import (
    OtherContent,
    SourceNotRemoved,
    holds,
    move_into,
    remove_copy,
    sha256_file,
    target_path,
)

log = structlog.get_logger()

_PREFIXED = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})_(.+)$")
_CLEAR_HINT = (
    "A different file is already at the target, most likely a partial copy left by a crash. "
    "Compare it with the source; if it is incomplete, delete the target and the worker "
    "finishes the move on its next scan."
)

_REMOVE_HINT = (
    "The PDF is filed at the target. The worker cannot delete the source: let it delete files in "
    "that folder, or close the program that has the file open. It tries again on every scan. You "
    "can also delete the source yourself."
)


def destination(settings: Settings, status: str) -> Path:
    """The folder a finished row's file belongs in."""
    return settings.failed_dir if status == DocStatus.failed else settings.processed_dir


def _same_folder(a: Path, b: Path) -> bool:
    return a.resolve() == b.resolve()


def _point_at(conn: Connection, document_id: UUID, path: Path) -> None:
    try:
        with conn.begin():
            repo.set_file_path(conn, document_id, path)
    except Exception:
        log.error("file_path_update_failed", document_id=str(document_id), exc_info=True)


def complete_move(
    conn: Connection, document_id: UUID, src: Path, dest_dir: Path, sha256: str
) -> Path | None:
    """Move ``src`` into ``dest_dir``. The row must already name the target.

    ``sha256`` is the row's: a file with other content is another document and is not touched.
    Returns the new path, also if another process has made this very move already, or None if
    the document was not moved (logged). If its file stayed at ``src``, the row is pointed back
    at it. If its file is gone, the row keeps naming the target.

    A file that was copied but cannot be deleted from ``src`` counts as not moved: the row names
    ``src``, so the scan knows the file, also after a restart, and it can still be read there.
    ``retry_moves`` reports it and tries the delete again.
    """
    target = target_path(src, dest_dir, document_id)
    try:
        return move_into(src, dest_dir, document_id, sha256)
    except SourceNotRemoved:
        _point_at(conn, document_id, src)
        return None
    except (OSError, OtherContent) as exc:
        blocked = isinstance(exc, FileExistsError)
        if blocked and holds(target, sha256):
            # The copy fallback finished but the process died before removing the source.
            try:
                if not remove_copy(src, target, sha256):
                    log.warning("source_replaced", file=str(src), moved_to=str(target))
            except OSError:
                _point_at(conn, document_id, src)
                return None
            log.info("move_finished", document_id=str(document_id), target=str(target))
            return target
        # Asked last: the other process may have finished during the comparison. If it finishes
        # after this, the row names a file that is gone, and ``retry_moves`` corrects it.
        gone = isinstance(exc, OtherContent) or not src.exists()
        if gone and holds(target, sha256):
            log.info("move_already_made", document_id=str(document_id), target=str(target))
            return target
        if gone:
            log.error("document_file_missing", document_id=str(document_id), file_path=str(src))
            return None
        log.error(
            "move_blocked" if blocked else "move_failed",
            document_id=str(document_id),
            source=str(src),
            target=str(target),
            **({"hint": _CLEAR_HINT} if blocked else {"error": str(exc)}),
        )
    _point_at(conn, document_id, src)
    return None


def _existed_before(src: Path, target: Path) -> bool:
    """True if ``src`` was there before ``target`` was written (so it is the copy's source)."""
    try:
        return src.stat().st_ctime <= target.stat().st_ctime
    except OSError:
        return False


def move_recorded(
    conn: Connection, document_id: UUID, src: Path, dest_dir: Path, sha256: str
) -> Path | None:
    """Record the target in the row, then move the file there (database first).

    A file already in ``dest_dir`` is left as it is (a retried file is not renamed twice).
    Returns the file's path afterwards, or None if it could not be moved (logged).
    """
    if _same_folder(src.parent, dest_dir):
        return src
    if not src.exists():
        log.error("document_file_missing", document_id=str(document_id), file_path=str(src))
        return None
    with conn.begin():
        repo.set_file_path(conn, document_id, target_path(src, dest_dir, document_id))
    return complete_move(conn, document_id, src, dest_dir, sha256)


def retry_moves(
    conn: Connection,
    settings: Settings,
    *,
    missing: set[UUID] | None = None,
    stuck: set[UUID] | None = None,
) -> int:
    """(d) Finished rows whose file is still in ``input/``: move each file where it belongs.

    This also files rows that ``claim_next`` failed (``missing_announcement_id``,
    ``lock_expired``), whose files were never moved.

    A file belongs to a row only if its content is the row's. A different PDF under the same name
    is a new document: the scan registers it, and here the row's own file counts as gone.

    A file that is gone from ``input/`` may have been moved by another process that was still
    copying when this row was pointed back. If the target holds the document, the row is set to
    it. If not, the file is missing: an error, logged once while its id is in ``missing``, which
    the caller keeps between ticks. If a different PDF has its old path, the row is set to the
    target all the same, so no two rows keep naming one path. Without ``missing`` the caller
    reports missing files itself.

    If the target holds the document already, only the old file has to go. While it cannot be
    deleted, the row keeps naming it: an error, logged once while its id is in ``stuck``, which
    the caller keeps too.
    Returns the number of rows put right.
    """
    with conn.begin():
        rows = repo.terminal_rows_in_folder(conn, settings.input_dir)
    moved = 0
    for row in rows:
        try:
            moved += _retry_move(conn, settings, row, missing, stuck)
        except OSError as exc:  # say, a name that is too long at the target
            log.error("move_failed", document_id=str(row.id), source=row.file_path, error=str(exc))
    return moved


def _retry_move(
    conn: Connection,
    settings: Settings,
    row: Row[Any],
    missing: set[UUID] | None,
    stuck: set[UUID] | None,
) -> bool:
    """One row of ``retry_moves``. Returns True if it was put right."""
    src = Path(row.file_path)
    dest = destination(settings, row.status)
    try:
        is_own = src.exists() and sha256_file(src) == row.content_sha256
    except FileNotFoundError:  # moved this very moment
        is_own = False
    except OSError as exc:  # in use, a share hiccup: the next tick tries again
        log.error("move_failed", document_id=str(row.id), source=str(src), error=str(exc))
        return False
    if not is_own:
        if stuck is not None:
            stuck.discard(row.id)
        target = target_path(src, dest, row.id)
        if holds(target, row.content_sha256):
            with conn.begin():
                repo.set_file_path(conn, row.id, target)
            log.info("move_already_made", document_id=str(row.id), target=str(target))
            return True
        if src.exists() and not target.exists():
            with conn.begin():
                repo.set_file_path(conn, row.id, target)
        if missing is not None and row.id not in missing:
            missing.add(row.id)
            log.error(
                "document_file_missing",
                document_id=str(row.id),
                file_path=row.file_path,
                status=str(row.status),
            )
        return False
    if missing is not None:
        missing.discard(row.id)
    if repo.waits_for_drop(row):
        return False  # its PDF is back: the scan retries it
    target = target_path(src, dest, row.id)
    if holds(target, row.content_sha256):
        return _source_removed(conn, row.id, src, target, row.content_sha256, stuck)
    return move_recorded(conn, row.id, src, dest, row.content_sha256) is not None


def _source_removed(
    conn: Connection,
    document_id: UUID,
    src: Path,
    target: Path,
    sha256: str,
    stuck: set[UUID] | None,
) -> bool:
    """Delete ``src``, whose copy is at ``target``, and only then point the row at the target.

    A crash in between leaves a row that names a file that is gone; ``retry_moves`` corrects it.
    """
    try:
        if not remove_copy(src, target, sha256):
            return False  # replaced this very moment: the next tick looks again
    except OSError as exc:
        if stuck is None or document_id not in stuck:
            log.error(
                "source_not_removed",
                document_id=str(document_id),
                source=str(src),
                target=str(target),
                error=str(exc),
                hint=_REMOVE_HINT,
            )
        if stuck is not None:
            stuck.add(document_id)
        return False
    if stuck is not None:
        stuck.discard(document_id)
    with conn.begin():
        repo.set_file_path(conn, document_id, target)
    log.info("move_finished", document_id=str(document_id), target=str(target))
    return True


def finish_stranded_input(
    conn: Connection, settings: Settings, path: Path, *, startup: bool = False
) -> bool:
    """A file in ``input/`` that no row names: is it a finished row's interrupted move?

    (a) A finished row with this name and content whose file is missing: finish the move.
    Only at ``startup``: a finished row whose target holds exactly these bytes, and this
    file existed before the target was written (its ctime is not later). Then the move
    finished but the worker died before removing the source (the copy fallback, the normal
    path between separate bind mounts), so the leftover is removed: its content is filed.
    A leftover can only exist because a worker died, and every start reconciles before its
    first scan, so the scan never removes anything: there an identical file is a person's
    re-drop and is registered (``duplicate``) as usual. If the ctime check fails or cannot
    be made, the file is registered too: the guard never falls back to deleting.
    (e) One whose target holds different bytes (a partial copy): point the row at this file
    and log the error; ``retry_moves`` then tries again on every tick.
    A row that failed because its file was gone or swapped has no interrupted move: its PDF
    has been dropped again, and registering it retries the row.
    Returns True if the file belonged to such a row (so it must not be registered again).
    """
    with conn.begin():
        named = repo.terminal_rows_by_name(conn, path.name)
    if not named:
        return False  # the common case: no need to hash the file here
    sha = sha256_file(path)
    rows = [
        r
        for r in named
        if r.content_sha256 == sha and Path(r.file_path) != path and not repo.waits_for_drop(r)
    ]
    for row in rows:
        target = Path(row.file_path)
        if not target.exists():
            log.warning("finishing_interrupted_move", document_id=str(row.id), source=str(path))
            complete_move(conn, row.id, path, target.parent, sha)
            return True
    for row in rows:
        target = Path(row.file_path)
        if not (startup and _existed_before(path, target)):
            continue
        try:
            removed = remove_copy(path, target, sha)
        except OSError:
            _point_at(conn, row.id, path)  # so the scan knows it; ``retry_moves`` reports it
            return True
        if removed:
            log.warning(
                "leftover_copy_removed",
                document_id=str(row.id),
                file=str(path),
                kept=str(target),
            )
            return True
    for row in rows:
        target = Path(row.file_path)
        if not holds(target, sha):
            # Another process was copying, and is done now.
            if not path.exists() and holds(target, sha):
                log.info("move_already_made", document_id=str(row.id), target=str(target))
                return True
            log.error(
                "move_blocked",
                document_id=str(row.id),
                source=str(path),
                target=str(target),
                hint=_CLEAR_HINT,
            )
            _point_at(conn, row.id, path)
            return True
    return False


def _search_other_folders(row: Row[Any], settings: Settings) -> Path | None:
    """A row's file that is missing from ``file_path``: look in the other folders."""
    recorded = Path(row.file_path)
    prefixed = f"{row.id}_{row.original_name}"
    for candidate in (
        settings.failed_dir / prefixed,
        settings.processed_dir / prefixed,
        settings.input_dir / prefixed,
    ):
        if candidate == recorded or not candidate.is_file():
            continue
        if sha256_file(candidate) == row.content_sha256:
            return candidate
    return None


def _repair_missing(conn: Connection, settings: Settings, missing: set[UUID]) -> int:
    with conn.begin():
        rows = repo.all_file_rows(conn)
    named: set[str] = set()
    with conn.begin():
        for folder in _folders(settings):
            named |= repo.file_paths_in_folder(conn, folder)
    repaired = 0
    for row in rows:
        try:
            repaired += _repair_row(conn, settings, row, named, missing)
        except OSError:  # a name that is too long, no permission: the others are still repaired
            log.error(
                "reconcile_row_failed",
                document_id=str(row.id),
                file_path=row.file_path,
                exc_info=True,
            )
    return repaired


def _repair_row(
    conn: Connection, settings: Settings, row: Row[Any], named: set[str], missing: set[UUID]
) -> bool:
    if Path(row.file_path).exists():
        return False
    found = _search_other_folders(row, settings)
    if found is None or str(found) in named:
        missing.add(row.id)
        log.error(
            "document_file_missing",
            document_id=str(row.id),
            file_path=row.file_path,
            status=str(row.status),
        )
        return False
    # Where the file belongs, whatever folder the row names: that may be ``input/``.
    dest = destination(settings, row.status)
    if row.status in repo.TERMINAL and not _same_folder(found.parent, dest):
        return move_recorded(conn, row.id, found, dest, row.content_sha256) is not None
    _point_at(conn, row.id, found)
    log.warning("file_path_repaired", document_id=str(row.id), file_path=str(found))
    return True


def _folders(settings: Settings) -> tuple[Path, Path, Path]:
    return settings.input_dir, settings.processed_dir, settings.failed_dir


def _pdfs(folder: Path) -> list[Path]:
    try:
        return sorted(
            p for p in folder.iterdir() if p.is_file() and not p.name.startswith((".", "~"))
        )
    except OSError as exc:
        log.error("folder_unreadable", folder=str(folder), error=str(exc))
        return []


def _input_side(conn: Connection, settings: Settings) -> int:
    with conn.begin():
        named = repo.file_paths_in_folder(conn, settings.input_dir)
    repaired = 0
    for path in _pdfs(settings.input_dir):
        if str(path) in named:
            continue
        try:
            if finish_stranded_input(conn, settings, path, startup=True) and not path.exists():
                repaired += 1
        except Exception:
            log.error("reconcile_file_failed", file=str(path), exc_info=True)
    return repaired


def _orphans(conn: Connection, settings: Settings) -> None:
    """(c) Files in ``processed/`` or ``failed/`` that no row names."""
    for folder in (settings.failed_dir, settings.processed_dir):
        with conn.begin():
            named = repo.file_paths_in_folder(conn, folder)
        for path in _pdfs(folder):
            if str(path) in named:
                continue
            try:
                _orphan(conn, settings, path, delete_stale=folder == settings.failed_dir)
            except Exception:
                log.error("reconcile_file_failed", file=str(path), exc_info=True)


def _orphan(conn: Connection, settings: Settings, path: Path, *, delete_stale: bool) -> None:
    match = _PREFIXED.match(path.name)
    row = None
    if match is not None:
        with conn.begin():
            row = repo.find_by_id(conn, UUID(match.group(1)))
    if (
        row is not None
        and row.status in repo.TERMINAL
        and Path(row.file_path).parent == settings.input_dir
        and path == target_path(Path(row.file_path), destination(settings, row.status), row.id)
        and holds(path, row.content_sha256)
    ):
        return  # filed; only its old file in input/ is still to be deleted
    if (
        delete_stale
        and row is not None
        # An old copy from a retry reset: the row's own file holds the same bytes.
        and remove_copy(path, Path(row.file_path), row.content_sha256)
    ):
        log.info("stale_copy_removed", document_id=str(row.id), file=str(path), kept=row.file_path)
        return
    log.warning(
        "orphan_file",
        file=str(path),
        document_id=str(row.id) if row is not None else None,
        hint="No row names this file. Check it and remove or re-drop it by hand.",
    )


def reconcile_paths(
    conn: Connection,
    settings: Settings,
    *,
    missing: set[UUID] | None = None,
    stuck: set[UUID] | None = None,
) -> int:
    """Repair every row whose file is not where ``file_path`` says. Returns the number repaired.

    Runs at startup, before the first scan. One bad file is logged and skipped; it never
    stops the rest. Rows whose file cannot be found anywhere are logged as errors,
    and their ids are added to ``missing``, so that ``retry_moves`` does not log them again.
    ``stuck`` is passed on to it.
    """
    repaired = retry_moves(conn, settings, stuck=stuck)
    repaired += _input_side(conn, settings)
    repaired += _repair_missing(conn, settings, missing if missing is not None else set())
    _orphans(conn, settings)
    log.info("reconcile_done", repaired=repaired)
    return repaired
