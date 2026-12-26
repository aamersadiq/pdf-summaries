import errno
import hashlib
import os
from pathlib import Path
from uuid import uuid4

import pytest
from structlog.testing import capture_logs
from tests.pipeline.helpers import events

from pdfsum.pipeline import files as files_module
from pdfsum.pipeline.files import (
    OtherContent,
    StabilityTracker,
    move_into,
    place_new,
    remove_copy,
    sha256_file,
    target_path,
)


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
    new = move_into(src, dest, doc_id, sha256_file(src))
    assert new == dest / f"{doc_id}_a.pdf"
    assert new.read_bytes() == b"data"
    assert not src.exists()


def test_move_into_creates_missing_dest_dir(tmp_path: Path) -> None:
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    new = move_into(src, tmp_path / "failed", uuid4(), sha256_file(src))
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
        move_into(src, dest, doc_id, sha256_file(src))
    assert existing.read_bytes() == b"old"
    assert src.read_bytes() == b"new"


def test_move_into_retry_after_crash_between_link_and_unlink(tmp_path: Path) -> None:
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    dest = tmp_path / "processed"
    dest.mkdir()
    doc_id = uuid4()
    target = dest / f"{doc_id}_a.pdf"
    os.link(src, target)  # the state a crash leaves behind
    assert move_into(src, dest, doc_id, sha256_file(src)) == target
    assert not src.exists()
    assert target.read_bytes() == b"data"


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EPERM])
def test_move_into_falls_back_to_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    def no_link(*_a: object, **_k: object) -> None:
        raise OSError(code, "no link")

    monkeypatch.setattr("pdfsum.pipeline.files.os.link", no_link)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    dest = tmp_path / "processed"
    doc_id = uuid4()
    new = move_into(src, dest, doc_id, sha256_file(src))
    assert new.read_bytes() == b"data"
    assert not src.exists()
    assert [p.name for p in dest.iterdir()] == [new.name]


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EPERM])
def test_fallback_refuses_overwrite_and_keeps_src(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    def no_link(*_a: object, **_k: object) -> None:
        raise OSError(code, "no link")

    monkeypatch.setattr("pdfsum.pipeline.files.os.link", no_link)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"new")
    dest = tmp_path / "processed"
    dest.mkdir()
    doc_id = uuid4()
    existing = dest / f"{doc_id}_a.pdf"
    existing.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        move_into(src, dest, doc_id, sha256_file(src))
    assert existing.read_bytes() == b"old"
    assert src.read_bytes() == b"new"
    assert [p.name for p in dest.iterdir()] == [existing.name]


def test_unrelated_oserror_is_not_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(*_a: object, **_k: object) -> None:
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr("pdfsum.pipeline.files.os.link", denied)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    with pytest.raises(OSError, match="denied"):
        move_into(src, tmp_path / "processed", uuid4(), sha256_file(src))
    assert src.exists()


@pytest.mark.parametrize("name", ["~$x.pdf", "._x.pdf", ".x.pdf"])
def test_hidden_and_lock_files_skipped(tmp_path: Path, name: str) -> None:
    (tmp_path / name).write_bytes(b"x")
    t = StabilityTracker()
    t.stable_files(tmp_path, now=100.0, stable_seconds=10)
    assert t.stable_files(tmp_path, now=110.0, stable_seconds=10) == []


def test_stat_error_on_one_file_skips_it_and_keeps_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad.pdf"
    good = tmp_path / "good.pdf"
    bad.write_bytes(b"x")
    good.write_bytes(b"y")
    real_stat = Path.stat

    def flaky_stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self.name == "bad.pdf":
            raise PermissionError(errno.EACCES, "denied", str(self))
        return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", flaky_stat)
    t = StabilityTracker()
    with capture_logs() as logs:
        t.stable_files(tmp_path, now=100.0, stable_seconds=10)
        assert t.stable_files(tmp_path, now=110.0, stable_seconds=10) == [good]
    assert any(
        e["event"] == "scan_stat_failed" and e["log_level"] == "warning" and e["file"] == str(bad)
        for e in logs
    )


def test_target_path_prefixes_id_once(tmp_path: Path) -> None:
    doc_id = uuid4()
    assert target_path(tmp_path / "a.pdf", tmp_path / "out", doc_id) == (
        tmp_path / "out" / f"{doc_id}_a.pdf"
    )
    already = tmp_path / "failed" / f"{doc_id}_a.pdf"
    assert target_path(already, tmp_path / "out", doc_id) == tmp_path / "out" / f"{doc_id}_a.pdf"
    # Another document's prefix is part of the name and is kept.
    other = uuid4()
    named = tmp_path / f"{other}_a.pdf"
    assert target_path(named, tmp_path / "out", doc_id).name == f"{doc_id}_{other}_a.pdf"


def test_move_into_does_not_prefix_twice(tmp_path: Path) -> None:
    doc_id = uuid4()
    failed = tmp_path / "failed"
    failed.mkdir()
    src = failed / f"{doc_id}_a.pdf"
    src.write_bytes(b"data")
    new = move_into(src, tmp_path / "processed", doc_id, sha256_file(src))
    assert new == tmp_path / "processed" / f"{doc_id}_a.pdf"
    assert new.read_bytes() == b"data"


# --- nothing is deleted or overwritten without proof that it is the right file ---

OWN = hashlib.sha256(b"own").hexdigest()
LINKS = pytest.mark.parametrize("links", [True, False], ids=["hard link", "copy"])


def _refuse_links(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_link(*_a: object, **_k: object) -> None:
        raise OSError(errno.EXDEV, "no link")

    monkeypatch.setattr("pdfsum.pipeline.files.os.link", no_link)


def _swap(src: Path) -> None:
    """Another PDF takes the place of ``src``, as a finished copy or a rename does."""
    new = src.with_name("incoming")
    new.write_bytes(b"another PDF")
    os.replace(new, src)


def test_move_into_does_not_touch_another_file(tmp_path: Path) -> None:
    src = tmp_path / "a.pdf"
    src.write_bytes(b"another PDF")
    with pytest.raises(OtherContent):
        move_into(src, tmp_path / "out", uuid4(), OWN)
    assert src.read_bytes() == b"another PDF" and not list((tmp_path / "out").iterdir())


@LINKS
@pytest.mark.parametrize("when", ["before", "after"])
def test_a_pdf_that_arrives_during_the_move_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, links: bool, when: str
) -> None:
    """It takes the source's place just before or just after the file is linked or copied."""
    src = tmp_path / "a.pdf"
    src.write_bytes(b"own")
    if not links:
        _refuse_links(monkeypatch)
    place = files_module.place_new

    def swapped(a: Path, b: Path) -> bool:
        if when == "before":
            _swap(src)
        linked = place(a, b)
        if when == "after":
            _swap(src)
        return linked

    monkeypatch.setattr(files_module, "place_new", swapped)
    doc_id = uuid4()
    out = tmp_path / "out"
    if when == "before":
        with pytest.raises(OtherContent):
            move_into(src, out, doc_id, OWN)
        assert not list(out.iterdir())
    else:
        assert move_into(src, out, doc_id, OWN).read_bytes() == b"own"
    assert src.read_bytes() == b"another PDF"


@LINKS
def test_place_new_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, links: bool
) -> None:
    if not links:
        _refuse_links(monkeypatch)
    src, target = tmp_path / "a", tmp_path / "b"
    src.write_bytes(b"new")
    target.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        place_new(src, target)
    assert target.read_bytes() == b"old"


@pytest.mark.parametrize(
    ("path", "kept", "removed"),
    [
        (b"own", b"own", True),
        (b"another PDF", b"own", False),
        (b"own", b"another PDF", False),  # then it is the last one
        (b"own", None, False),
        (None, b"own", True),
    ],
)
def test_remove_copy(tmp_path: Path, path: bytes | None, kept: bytes | None, removed: bool) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    for file, content in ((a, path), (b, kept)):
        if content is not None:
            file.write_bytes(content)
    assert remove_copy(a, b, OWN) is removed
    assert a.exists() is (path is not None and not removed)
    assert b.exists() is (kept is not None)


def test_remove_copy_keeps_a_file_that_is_the_kept_one_itself(tmp_path: Path) -> None:
    a = tmp_path / "a"
    a.write_bytes(b"own")
    assert remove_copy(a, a, OWN) is False and a.exists()
    os.link(a, tmp_path / "b")  # two names of one file: one may go
    assert remove_copy(a, tmp_path / "b", OWN) is True and (tmp_path / "b").exists()


def test_a_file_that_is_no_pdf_is_named_in_the_log_once(tmp_path: Path) -> None:
    tracker = StabilityTracker()
    for name in ("notes.docx", ".gitkeep", "~$notes.docx", "a.pdf"):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "folder").mkdir()
    with capture_logs() as logs:
        for now in range(0, 60, 10):
            stable = tracker.stable_files(tmp_path, float(now), 10)
    assert [p.name for p in stable] == ["a.pdf"]
    (line,) = events(logs, "not_a_pdf")
    assert line["log_level"] == "warning" and line["file"] == str(tmp_path / "notes.docx")
    assert ".pdf" in line["hint"]

    (tmp_path / "notes.docx").unlink()  # a new file with that name is named again
    tracker.stable_files(tmp_path, 60.0, 10)
    (tmp_path / "notes.docx").write_bytes(b"y")
    with capture_logs() as logs:
        tracker.stable_files(tmp_path, 70.0, 10)
        assert events(logs, "not_a_pdf") == []  # still being copied, perhaps under another name
        tracker.stable_files(tmp_path, 80.0, 10)
    assert len(events(logs, "not_a_pdf")) == 1
