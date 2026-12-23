import os
from pathlib import Path
from uuid import uuid4

import pytest

from pdfsum.pipeline.files import StabilityTracker, move_into, sha256_file


def test_sha256_known_value(tmp_path: Path) -> None:
    f = tmp_path / "a.pdf"
    f.write_bytes(b"abc")
    assert sha256_file(f) == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_sha256_large_file_in_chunks(tmp_path: Path) -> None:
    f = tmp_path / "big.pdf"
    f.write_bytes(b"x" * (3 * 1024 * 1024 + 7))
    assert len(sha256_file(f)) == 64


def test_new_file_not_stable_on_first_scan(tmp_path: Path) -> None:
    (tmp_path / "a.pdf").write_bytes(b"x")
    assert StabilityTracker().stable_files(tmp_path, now=100.0, stable_seconds=10) == []


def test_file_stable_after_unchanged_interval(tmp_path: Path) -> None:
    p = tmp_path / "a.pdf"
    p.write_bytes(b"x")
    t = StabilityTracker()
    t.stable_files(tmp_path, now=100.0, stable_seconds=10)
    assert t.stable_files(tmp_path, now=110.0, stable_seconds=10) == [p]


def test_not_stable_before_interval(tmp_path: Path) -> None:
    (tmp_path / "a.pdf").write_bytes(b"x")
    t = StabilityTracker()
    t.stable_files(tmp_path, now=100.0, stable_seconds=10)
    assert t.stable_files(tmp_path, now=105.0, stable_seconds=10) == []


def test_growing_file_not_stable(tmp_path: Path) -> None:
    p = tmp_path / "a.pdf"
    p.write_bytes(b"x")
    t = StabilityTracker()
    t.stable_files(tmp_path, now=100.0, stable_seconds=10)
    with p.open("ab") as fh:
        fh.write(b"more")
    assert t.stable_files(tmp_path, now=110.0, stable_seconds=10) == []
    # Once it stops changing, it becomes stable relative to the new baseline.
    assert t.stable_files(tmp_path, now=120.0, stable_seconds=10) == [p]


def test_same_size_new_mtime_not_stable(tmp_path: Path) -> None:
    p = tmp_path / "a.pdf"
    p.write_bytes(b"x")
    t = StabilityTracker()
    t.stable_files(tmp_path, now=100.0, stable_seconds=10)
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert t.stable_files(tmp_path, now=110.0, stable_seconds=10) == []


def test_uppercase_extension_found(tmp_path: Path) -> None:
    p = tmp_path / "A.PDF"
    p.write_bytes(b"x")
    t = StabilityTracker()
    t.stable_files(tmp_path, now=100.0, stable_seconds=10)
    assert t.stable_files(tmp_path, now=110.0, stable_seconds=10) == [p]


def test_non_pdf_and_subfolders_ignored(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.pdf").write_bytes(b"x")
    (tmp_path / "dir.pdf").mkdir()
    t = StabilityTracker()
    t.stable_files(tmp_path, now=100.0, stable_seconds=10)
    assert t.stable_files(tmp_path, now=110.0, stable_seconds=10) == []


def test_disappeared_file_is_forgotten(tmp_path: Path) -> None:
    p = tmp_path / "a.pdf"
    p.write_bytes(b"x")
    t = StabilityTracker()
    t.stable_files(tmp_path, now=100.0, stable_seconds=10)
    p.unlink()
    t.stable_files(tmp_path, now=105.0, stable_seconds=10)
    p.write_bytes(b"x")  # same name comes back: treated as new
    assert t.stable_files(tmp_path, now=110.0, stable_seconds=10) == []


def test_move_into_prefixes_id(tmp_path: Path) -> None:
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    dest = tmp_path / "processed"
    dest.mkdir()
    doc_id = uuid4()
    new = move_into(src, dest, doc_id)
    assert new == dest / f"{doc_id}_a.pdf"
    assert new.read_bytes() == b"data"
    assert not src.exists()


def test_move_into_creates_missing_dest_dir(tmp_path: Path) -> None:
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    new = move_into(src, tmp_path / "failed", uuid4())
    assert new.exists()


def test_move_into_refuses_overwrite(tmp_path: Path) -> None:
    src = tmp_path / "a.pdf"
    src.write_bytes(b"new")
    dest = tmp_path / "processed"
    dest.mkdir()
    doc_id = uuid4()
    existing = dest / f"{doc_id}_a.pdf"
    existing.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        move_into(src, dest, doc_id)
    assert existing.read_bytes() == b"old"
    assert src.read_bytes() == b"new"
