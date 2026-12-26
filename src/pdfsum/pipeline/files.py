"""File helpers: hashing, spotting finished copies, and moving files."""

import contextlib
import errno
import hashlib
import os
import shutil
from pathlib import Path
from uuid import UUID

import structlog

log = structlog.get_logger()

_CHUNK_BYTES = 1024 * 1024
# Errors that mean "cannot hard-link here"; anything else is a real failure.
_NO_HARD_LINK_ERRNOS = frozenset(
    {errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS}
)


def sha256_file(path: Path) -> str:
    """Return the SHA-256 of a file as 64 lower-case hex characters.

    Reads in 1 MiB chunks, so a large PDF is never loaded into memory whole.
    """
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


_NOT_A_PDF = (
    "Only files whose name ends in .pdf are read, and only directly in this folder. Rename it if "
    "it is a PDF; else remove it."
)


class StabilityTracker:
    """Spots PDFs that have finished being copied into a folder.

    A file counts as stable once its (size, modified time) has been the same
    at an earlier scan at least ``stable_seconds`` ago. Any change restarts
    the clock. Files that vanish are forgotten. Only the top level of the
    folder is scanned. A file that cannot be read (stat fails) is logged and
    skipped, so one bad entry never stops the scan.

    A file whose name does not end in ``.pdf`` is never returned. Once it is stable it is named in
    the log, once. Hidden and temporary files (``.gitkeep``, ``~$x.docx``) are passed over.
    """

    def __init__(self) -> None:
        # path -> (size, mtime_ns, time this exact (size, mtime) was first seen)
        self._seen: dict[Path, tuple[int, int, float]] = {}
        self._not_pdfs: set[Path] = set()  # those the log has named

    def stable_files(self, input_dir: Path, now: float, stable_seconds: int) -> list[Path]:
        current: dict[Path, tuple[int, int, float]] = {}
        stable: list[Path] = []
        for path in sorted(input_dir.iterdir()):
            if path.name.startswith((".", "~")):
                continue
            try:
                if not path.is_file():
                    continue
                st = path.stat()
            except FileNotFoundError:  # removed while scanning
                continue
            except OSError as exc:  # one unreadable entry must not stop the scan
                log.warning("scan_stat_failed", file=str(path), error=str(exc))
                continue
            previous = self._seen.get(path)
            if previous is not None and previous[:2] == (st.st_size, st.st_mtime_ns):
                first_seen = previous[2]
            else:
                first_seen = now
            current[path] = (st.st_size, st.st_mtime_ns, first_seen)
            if previous is None or now - first_seen < stable_seconds:
                continue
            if path.suffix.lower() == ".pdf":
                stable.append(path)
            elif path not in self._not_pdfs:
                self._not_pdfs.add(path)
                log.warning("not_a_pdf", file=str(path), hint=_NOT_A_PDF)
        self._seen = current
        self._not_pdfs &= current.keys()
        return stable


def target_path(src: Path, dest_dir: Path, document_id: UUID) -> Path:
    """Where ``move_into`` puts ``src``: ``dest_dir/<document_id>_<name>``.

    A name that already starts with this document's prefix (a retried file read from
    ``failed/``) keeps it, so a file is never renamed twice.
    """
    prefix = f"{document_id}_"
    name = src.name if src.name.startswith(prefix) else prefix + src.name
    return dest_dir / name


class OtherContent(Exception):
    """The file at a document's path is not that document: its SHA-256 is another one."""


class SourceNotRemoved(Exception):
    """The document is at its target, whole, but its old file cannot be deleted."""


def holds(path: Path, sha256: str) -> bool:
    """True if ``path`` is there and has this content. A file that cannot be read does not."""
    try:
        return path.is_file() and sha256_file(path) == sha256
    except OSError:
        return False


def _stamp(path: Path) -> tuple[int, int]:
    """Changes when a file is replaced or written to. (Not the inode: some bind mounts and shares
    give a file a new one.)"""
    st = path.stat()
    return st.st_size, st.st_mtime_ns


def remove_copy(path: Path, kept: Path, sha256: str) -> bool:
    """Delete ``path`` only if it has this content and ``kept``, another file, has it too.

    Returns True if ``path`` is gone afterwards, False if it was left alone. Every PDF the app
    deletes goes through here or through ``move_into``.
    """
    try:
        before = _stamp(path)
        if not holds(kept, sha256) or sha256_file(path) != sha256:
            return False
        if os.path.samefile(path, kept) and path.stat().st_nlink < 2:
            return False  # one file under two spellings of its name, not two copies
        if _stamp(path) != before:
            return False  # another file took its place while it was read
        path.unlink()
    except FileNotFoundError:
        return not path.exists()
    return True


def place_new(src: Path, target: Path) -> bool:
    """Give ``target`` the content of ``src``. Raises ``FileExistsError`` rather than overwrite.

    Returns True if both are now names of one file (a hard link), False if it was copied.

    A plain check-then-``rename`` is not safe because on Linux ``rename`` silently replaces an
    existing file, and another process could create the target between the check and the rename.
    ``os.link`` fails atomically if the target exists. If hard links are not possible (another
    drive, or a share or bind mount that refuses them), the target is created with
    ``open(..., "xb")``, which is also atomic and never overwrites, and fsynced.
    """
    try:
        os.link(src, target)
    except OSError as exc:
        if isinstance(exc, FileExistsError) or exc.errno not in _NO_HARD_LINK_ERRNOS:
            raise
        _copy_into_place(src, target)
        return False
    return True


def move_into(src: Path, dest_dir: Path, document_id: UUID, sha256: str) -> Path:
    """Move ``src`` to ``target_path(src, dest_dir, document_id)`` and return the new path.

    Never overwrites: raises ``FileExistsError`` if a different file is already at the target.
    Never moves or deletes another document: raises ``OtherContent`` if ``src`` does not have
    this SHA-256. People can replace a file in ``input/`` at any moment, so the target is
    checked too, and ``src`` is removed only if it is still the file that was read. If another
    one took its place, that one stays for the next scan. Raises ``SourceNotRemoved`` if the
    target is complete but ``src`` cannot be deleted.

    Safe to retry after a crash. If the process died between the link and the
    unlink, ``src`` and the target are the same file; the retry just removes
    ``src`` and returns the target. A copy is fsynced before ``src`` is removed,
    so a power cut cannot lose the file.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = target_path(src, dest_dir, document_id)
    before = _stamp(src)
    if sha256_file(src) != sha256:
        raise OtherContent(f"another document is at {src}")
    try:
        linked = place_new(src, target)
    except FileExistsError:
        if not os.path.samefile(src, target):
            raise
        linked = True
    placed = sha256_file(target)
    if placed != sha256:  # replaced after it was read
        if not linked:
            target.unlink()  # our own copy, made a moment ago under a name that was free
        elif not remove_copy(target, src, placed):  # it may be the last one: a person must look
            log.error("other_pdf_at_target", file=str(target))
        raise OtherContent(f"another document is at {src}")
    try:
        if _stamp(src) == before:
            src.unlink()
        else:
            log.warning("source_replaced", file=str(src), moved_to=str(target))
    except FileNotFoundError:
        pass  # another process has removed it: the document is at the target
    except OSError as exc:
        raise SourceNotRemoved(str(exc)) from exc
    return target


def _copy_into_place(src: Path, target: Path) -> None:
    # "xb" raises FileExistsError if the target exists (O_EXCL), so no overwrite.
    with src.open("rb") as r, target.open("xb") as w:
        try:
            shutil.copyfileobj(r, w, _CHUNK_BYTES)
            w.flush()
            os.fsync(w.fileno())
        except BaseException:
            w.close()
            target.unlink(missing_ok=True)  # never leave a partial file behind
            raise
    with contextlib.suppress(OSError):  # times and mode only; some mounts refuse to set them
        shutil.copystat(src, target)
    _fsync_dir(target.parent)


def _fsync_dir(directory: Path) -> None:
    """Flush a directory entry to disk. Not possible on every platform."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
