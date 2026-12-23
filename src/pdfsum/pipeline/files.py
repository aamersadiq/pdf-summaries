"""File helpers: hashing, spotting finished copies, and moving files."""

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


class StabilityTracker:
    """Spots PDFs that have finished being copied into a folder.

    A file counts as stable once its (size, modified time) has been the same
    at an earlier scan at least ``stable_seconds`` ago. Any change restarts
    the clock. Files that vanish are forgotten. Only the top level of the
    folder is scanned. A file that cannot be read (stat fails) is logged and
    skipped, so one bad entry never stops the scan.
    """

    def __init__(self) -> None:
        # path -> (size, mtime_ns, time this exact (size, mtime) was first seen)
        self._seen: dict[Path, tuple[int, int, float]] = {}

    def stable_files(self, input_dir: Path, now: float, stable_seconds: int) -> list[Path]:
        current: dict[Path, tuple[int, int, float]] = {}
        stable: list[Path] = []
        for path in sorted(input_dir.iterdir()):
            if path.name.startswith((".", "~")) or path.suffix.lower() != ".pdf":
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
            if previous is not None and now - first_seen >= stable_seconds:
                stable.append(path)
        self._seen = current
        return stable


def target_path(src: Path, dest_dir: Path, document_id: UUID) -> Path:
    """Where ``move_into`` puts ``src``: ``dest_dir/<document_id>_<name>``.

    A name that already starts with this document's prefix (a retried file read from
    ``failed/``) keeps it, so a file is never renamed twice.
    """
    prefix = f"{document_id}_"
    name = src.name if src.name.startswith(prefix) else prefix + src.name
    return dest_dir / name


def move_into(src: Path, dest_dir: Path, document_id: UUID) -> Path:
    """Move ``src`` to ``target_path(src, dest_dir, document_id)`` and return the new path.

    Never overwrites: raises ``FileExistsError`` if a different file is already
    at the target. A plain check-then-``rename`` is not safe because on Linux
    ``rename`` silently replaces an existing file, and another process could
    create the target between the check and the rename. ``os.link`` fails
    atomically if the target exists, so we hard-link to the new name, then
    remove the old one.

    Safe to retry after a crash. If the process died between the link and the
    unlink, ``src`` and the target are the same file; the retry just removes
    ``src`` and returns the target.

    If hard links are not possible (another drive, or a share or bind mount
    that refuses them), we create the target with ``open(..., "xb")``, which
    is also atomic and never overwrites, copy into it, and fsync it before
    removing ``src``, so a power cut cannot lose the file.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = target_path(src, dest_dir, document_id)
    try:
        os.link(src, target)
    except FileExistsError:
        if not os.path.samefile(src, target):
            raise
    except OSError as exc:
        if exc.errno not in _NO_HARD_LINK_ERRNOS:
            raise
        _copy_into_place(src, target)
    src.unlink()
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
