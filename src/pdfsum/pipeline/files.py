"""File helpers: hashing, spotting finished copies, and moving files."""

import hashlib
import os
import shutil
from pathlib import Path
from uuid import UUID, uuid4

_CHUNK_BYTES = 1024 * 1024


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
    folder is scanned.
    """

    def __init__(self) -> None:
        # path -> (size, mtime_ns, time this exact (size, mtime) was first seen)
        self._seen: dict[Path, tuple[int, int, float]] = {}

    def stable_files(self, input_dir: Path, now: float, stable_seconds: int) -> list[Path]:
        current: dict[Path, tuple[int, int, float]] = {}
        stable: list[Path] = []
        for path in sorted(input_dir.iterdir()):
            if path.suffix.lower() != ".pdf":
                continue
            try:
                if not path.is_file():
                    continue
                st = path.stat()
            except FileNotFoundError:  # removed while scanning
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


def move_into(src: Path, dest_dir: Path, document_id: UUID) -> Path:
    """Move ``src`` to ``dest_dir/<document_id>_<name>`` and return the new path.

    Never overwrites: raises ``FileExistsError`` if the target exists. A plain
    check-then-``rename`` is not safe because on Linux ``rename`` silently
    replaces an existing file, and another process could create the target
    between the check and the rename. ``os.link`` fails atomically if the
    target exists, so we hard-link to the new name, then remove the old one.
    If the link cannot be made across folders or drives (``OSError`` other
    than "exists"), we copy to a temporary name next to the target, link that
    into place the same way, and then remove the temporary file and the source.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"{document_id}_{src.name}"
    try:
        os.link(src, target)
    except FileExistsError:
        raise
    except OSError:
        _copy_into_place(src, target)
    src.unlink()
    return target


def _copy_into_place(src: Path, target: Path) -> None:
    tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    shutil.copy2(src, tmp)
    try:
        os.link(tmp, target)  # raises FileExistsError if target appeared
    finally:
        tmp.unlink(missing_ok=True)
