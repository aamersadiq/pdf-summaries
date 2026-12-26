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
(e) A hard crash during the copy fallback of ``move_into`` left a partial file at the
    target. The move refuses to overwrite it; the error names both paths and the source is
    left in place, with the row pointing at it. An operator removes the partial file, and
    the next tick finishes the move (see ARCHITECTURE.md §7 and the README).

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
from pdfsum.pipeline.files import move_into, sha256_file, target_path

log = structlog.get_logger()

_PREFIXED = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})_(.+)$")
_CLEAR_HINT = (
    "A different file is already at the target, most likely a partial copy left by a crash. "
    "Compare it with the source; if it is incomplete, delete the target and the worker "
    "finishes the move on its next scan."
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


def complete_move(conn: Connection, document_id: UUID, src: Path, dest_dir: Path) -> Path | None:
    """Move ``src`` into ``dest_dir``. The row must already name the target.

    Returns the new path, also if another process has made this very move already, or None if
    the file stayed where it was. Then the row is pointed back at ``src``, so it still says
    where the file really is, and the error is logged.
    """
    target = target_path(src, dest_dir, document_id)
    try:
        return move_into(src, dest_dir, document_id)
    except OSError as exc:
        blocked = isinstance(exc, FileExistsError)
        if blocked and _is_same_content(src, target):
            # The copy fallback finished but the process died before removing the source.
            src.unlink(missing_ok=True)
            log.info("move_finished", document_id=str(document_id), target=str(target))
            return target
        # Asked last: the other process may have finished during the comparison. If it finishes
        # after this, the row names a file that is gone, and ``retry_moves`` corrects it.
        if _moved_already(src, target):
            log.info("move_already_made", document_id=str(document_id), target=str(target))
            return target
        log.error(
            "move_blocked" if blocked else "move_failed",
            document_id=str(document_id),
            source=str(src),
            target=str(target),
            **({"hint": _CLEAR_HINT} if blocked else {"error": str(exc)}),
        )
    _point_at(conn, document_id, src)
    return None


def _moved_already(src: Path, target: Path) -> bool:
    """True if ``src`` is gone and ``target``, whose name holds the document's id, is there.

    A move removes its source last, so the target is then complete.
    """
    try:
        return not src.exists() and target.is_file()
    except OSError:
        return False


def _existed_before(src: Path, target: Path) -> bool:
    """True if ``src`` was there before ``target`` was written (so it is the copy's source)."""
    try:
        return src.stat().st_ctime <= target.stat().st_ctime
    except OSError:
        return False


def _is_same_content(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_size == b.stat().st_size and sha256_file(a) == sha256_file(b)
    except OSError:
        return False


def _holds(path: Path, sha256: str) -> bool:
    try:
        return path.is_file() and sha256_file(path) == sha256
    except OSError:
        return False


def move_recorded(conn: Connection, document_id: UUID, src: Path, dest_dir: Path) -> Path | None:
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
    return complete_move(conn, document_id, src, dest_dir)


def retry_moves(conn: Connection, settings: Settings, *, missing: set[UUID] | None = None) -> int:
    """(d) Finished rows whose file is still in ``input/``: move each file where it belongs.

    This also files rows that ``claim_next`` failed (``missing_announcement_id``,
    ``lock_expired``), whose files were never moved.

    A file that is gone from ``input/`` may have been moved by another process that was still
    copying when this row was pointed back. If the target holds the document, the row is set to
    it. If not, the file is missing: an error, logged once while its id is in ``missing``, which
    the caller keeps between ticks. Without ``missing`` the caller reports missing files itself.
    Returns the number of rows put right.
    """
    with conn.begin():
        rows = repo.terminal_rows_in_folder(conn, settings.input_dir)
    moved = 0
    for row in rows:
        src = Path(row.file_path)
        dest = destination(settings, row.status)
        if not src.exists():
            target = target_path(src, dest, row.id)
            if _holds(target, row.content_sha256):
                with conn.begin():
                    repo.set_file_path(conn, row.id, target)
                log.info("move_already_made", document_id=str(row.id), target=str(target))
                moved += 1
            elif missing is not None and row.id not in missing:
                missing.add(row.id)
                log.error(
                    "document_file_missing",
                    document_id=str(row.id),
                    file_path=row.file_path,
                    status=str(row.status),
                )
            continue
        if missing is not None:
            missing.discard(row.id)
        if move_recorded(conn, row.id, src, dest) is not None:
            moved += 1
    return moved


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
    Returns True if the file belonged to such a row (so it must not be registered again).
    """
    with conn.begin():
        named = repo.terminal_rows_by_name(conn, path.name)
    if not named:
        return False  # the common case: no need to hash the file here
    sha = sha256_file(path)
    rows = [r for r in named if r.content_sha256 == sha and Path(r.file_path) != path]
    for row in rows:
        target = Path(row.file_path)
        if not target.exists():
            log.warning("finishing_interrupted_move", document_id=str(row.id), source=str(path))
            complete_move(conn, row.id, path, target.parent)
            return True
    for row in rows:
        target = Path(row.file_path)
        if startup and _is_same_content(path, target) and _existed_before(path, target):
            path.unlink()
            log.warning(
                "leftover_copy_removed",
                document_id=str(row.id),
                file=str(path),
                kept=str(target),
            )
            return True
    for row in rows:
        target = Path(row.file_path)
        if not _is_same_content(path, target):
            if _moved_already(path, target):  # another process was copying, and is done now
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
        recorded = Path(row.file_path)
        if recorded.exists():
            continue
        found = _search_other_folders(row, settings)
        if found is None or str(found) in named:
            missing.add(row.id)
            log.error(
                "document_file_missing",
                document_id=str(row.id),
                file_path=row.file_path,
                status=str(row.status),
            )
            continue
        # Where the file belongs, whatever folder the row names: that may be ``input/``.
        dest = destination(settings, row.status)
        if row.status in repo.TERMINAL and not _same_folder(found.parent, dest):
            if move_recorded(conn, row.id, found, dest) is not None:
                repaired += 1
        else:
            _point_at(conn, row.id, found)
            log.warning("file_path_repaired", document_id=str(row.id), file_path=str(found))
            repaired += 1
    return repaired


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
                _orphan(conn, path, delete_stale=folder == settings.failed_dir)
            except Exception:
                log.error("reconcile_file_failed", file=str(path), exc_info=True)


def _orphan(conn: Connection, path: Path, *, delete_stale: bool) -> None:
    match = _PREFIXED.match(path.name)
    row = None
    if match is not None:
        with conn.begin():
            row = repo.find_by_id(conn, UUID(match.group(1)))
    if (
        delete_stale
        and row is not None
        and Path(row.file_path).exists()
        and sha256_file(path) == row.content_sha256
    ):
        # An old copy from a retry reset: the row's own file holds the same bytes.
        path.unlink()
        log.info("stale_copy_removed", document_id=str(row.id), file=str(path), kept=row.file_path)
        return
    log.warning(
        "orphan_file",
        file=str(path),
        document_id=str(row.id) if row is not None else None,
        hint="No row names this file. Check it and remove or re-drop it by hand.",
    )


def reconcile_paths(
    conn: Connection, settings: Settings, *, missing: set[UUID] | None = None
) -> int:
    """Repair every row whose file is not where ``file_path`` says. Returns the number repaired.

    Runs at startup, before the first scan. One bad file is logged and skipped; it never
    stops the rest. Rows whose file cannot be found anywhere are logged as errors,
    and their ids are added to ``missing``, so that ``retry_moves`` does not log them again.
    """
    repaired = retry_moves(conn, settings)
    repaired += _input_side(conn, settings)
    repaired += _repair_missing(conn, settings, missing if missing is not None else set())
    _orphans(conn, settings)
    log.info("reconcile_done", repaired=repaired)
    return repaired
