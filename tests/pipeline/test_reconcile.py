"""Startup reconcile: every crash window between "row committed" and "file moved" is repaired."""

import errno
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, insert
from structlog.testing import capture_logs
from tests.pipeline.helpers import all_rows, doc_row, events, names

from pdfsum.config import Settings
from pdfsum.db.schema import documents
from pdfsum.pipeline import reconcile as reconcile_module
from pdfsum.pipeline import register as register_module
from pdfsum.pipeline.files import sha256_file
from pdfsum.pipeline.reconcile import (
    complete_move,
    finish_stranded_input,
    reconcile_paths,
    retry_moves,
)
from pdfsum.pipeline.register import RegisterOutcome, register_file
from pdfsum.pipeline.worker import Worker, fake_summarise

pytestmark = pytest.mark.integration


class Crash(BaseException):
    """Stands in for the process dying: nothing after it runs, no handler catches it."""


def _crash(*_args: object, **_kwargs: object) -> None:
    raise Crash


def _add(engine: Engine, **values: object) -> uuid.UUID:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "asx_announcement_id": None,
        "original_name": "a.pdf",
        "content_sha256": "0" * 64,
        "status": "failed",
    }
    base.update(values)
    with engine.begin() as c:
        c.execute(insert(documents).values(**base))
    return base["id"]  # type: ignore[return-value]


def _reconcile(engine: Engine, settings: Settings) -> int:
    with engine.connect() as conn:
        return reconcile_paths(conn, settings)


def test_reconcile_finishes_move_when_row_updated_but_file_not_moved(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a) Register committed the row with its final path, then died before the move.

    Two no-ID drops of the same file share name and content; the row whose file is
    missing is the one repaired.
    """
    first = folders.input_dir / "report.pdf"
    first.write_bytes(b"same bytes")
    with db.connect() as conn:
        outcome, first_id = register_file(conn, first, folders)
    assert outcome is RegisterOutcome.NO_ID
    first_target = Path(doc_row(db, first_id)["file_path"])
    assert first_target.exists()

    again = folders.input_dir / "report.pdf"
    again.write_bytes(b"same bytes")
    monkeypatch.setattr(register_module, "move_into", _crash)
    with db.connect() as conn, pytest.raises(Crash):
        register_file(conn, again, folders)
    monkeypatch.undo()
    second = next(r for r in all_rows(db) if r["id"] != first_id)
    assert Path(second["file_path"]).parent == folders.failed_dir
    assert again.exists()  # the crash left it in input/

    assert _reconcile(db, folders) == 1

    assert names(folders.input_dir) == []
    assert Path(second["file_path"]).read_bytes() == b"same bytes"
    assert first_target.read_bytes() == b"same bytes"
    assert sorted(names(folders.failed_dir)) == sorted(
        [first_target.name, Path(second["file_path"]).name]
    )
    assert _reconcile(db, folders) == 0  # nothing left to do


def test_reconcile_finishes_move_for_a_success_saved_from_failed_dir(
    db: Engine, folders: Settings
) -> None:
    """A retried file (read from failed/) was saved as success, then the worker died."""
    doc_id = uuid.uuid4()
    stranded = folders.failed_dir / f"{doc_id}_a.pdf"
    stranded.write_bytes(b"pdf")
    target = folders.processed_dir / f"{doc_id}_a.pdf"
    _add(
        db,
        id=doc_id,
        status="success",
        asx_announcement_id="02791234",
        file_path=str(target),
        content_sha256=sha256_file(stranded),
    )
    assert _reconcile(db, folders) == 1
    assert target.read_bytes() == b"pdf"
    assert not stranded.exists()


def test_reconcile_deletes_old_failed_copy_left_by_retry_reset(
    db: Engine, folders: Settings
) -> None:
    """(c) RETRY_RESET committed (row points at the new file), then died before the delete."""
    new = folders.input_dir / "BHP_02791234.pdf"
    new.write_bytes(b"pdf bytes")
    doc_id = _add(
        db,
        status="pending",
        asx_announcement_id="02791234",
        original_name=new.name,
        file_path=str(new),
        content_sha256=sha256_file(new),
    )
    old = folders.failed_dir / f"{doc_id}_{new.name}"
    old.write_bytes(b"pdf bytes")

    with capture_logs() as logs:
        _reconcile(db, folders)

    assert not old.exists()
    assert new.exists()
    assert events(logs, "stale_copy_removed")


def test_reconcile_keeps_and_reports_an_orphan_with_different_content(
    db: Engine, folders: Settings
) -> None:
    new = folders.input_dir / "BHP_02791234.pdf"
    new.write_bytes(b"pdf bytes")
    doc_id = _add(
        db,
        status="pending",
        asx_announcement_id="02791234",
        original_name=new.name,
        file_path=str(new),
        content_sha256=sha256_file(new),
    )
    other = folders.failed_dir / f"{doc_id}_{new.name}"
    other.write_bytes(b"something else")
    stray = folders.failed_dir / "no-prefix.pdf"
    stray.write_bytes(b"x")

    with capture_logs() as logs:
        _reconcile(db, folders)

    assert other.read_bytes() == b"something else"
    assert stray.exists()
    orphans = events(logs, "orphan_file")
    assert {e["file"] for e in orphans} == {str(other), str(stray)}
    assert all(e["log_level"] == "warning" for e in orphans)


def test_reconcile_never_deletes_the_only_copy(db: Engine, folders: Settings) -> None:
    """An unreferenced failed/ file whose row's file is missing is that row's file: keep it."""
    doc_id = uuid.uuid4()
    only_copy = folders.failed_dir / f"{doc_id}_a.pdf"
    only_copy.write_bytes(b"pdf")
    _add(
        db,
        id=doc_id,
        status="pending",
        asx_announcement_id="02791234",
        file_path=str(folders.input_dir / "a.pdf"),  # gone
        content_sha256=sha256_file(only_copy),
    )
    assert _reconcile(db, folders) == 1
    assert only_copy.exists()
    assert doc_row(db, doc_id)["file_path"] == str(only_copy)


def test_reconcile_retries_a_failed_move_back_to_input(db: Engine, folders: Settings) -> None:
    """(d) The move failed and register put file_path back to input/: retry it."""
    stuck = folders.input_dir / "report.pdf"
    stuck.write_bytes(b"pdf")
    dup = folders.input_dir / "copy.pdf"
    dup.write_bytes(b"dup")
    failed_id = _add(db, status="failed", file_path=str(stuck), last_error="no_announcement_id")
    dup_id = _add(db, status="duplicate", original_name="copy.pdf", file_path=str(dup))

    assert _reconcile(db, folders) == 2

    failed_target = folders.failed_dir / f"{failed_id}_report.pdf"
    assert doc_row(db, failed_id)["file_path"] == str(failed_target)
    assert doc_row(db, dup_id)["file_path"] == str(folders.processed_dir / f"{dup_id}_copy.pdf")
    assert names(folders.input_dir) == []


def test_reconcile_logs_error_when_the_retried_move_fails_again(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck = folders.input_dir / "report.pdf"
    stuck.write_bytes(b"pdf")
    doc_id = _add(db, status="failed", file_path=str(stuck))

    def denied(*_a: object, **_k: object) -> Path:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(reconcile_module, "move_into", denied)
    with capture_logs() as logs:
        assert _reconcile(db, folders) == 0

    assert stuck.exists()
    assert doc_row(db, doc_id)["file_path"] == str(stuck)  # still says where it really is
    failures = events(logs, "move_failed")
    assert failures and failures[0]["log_level"] == "error"


def test_reconcile_reports_partial_target_and_leaves_source(db: Engine, folders: Settings) -> None:
    """(e) A hard crash mid-copy left a partial target; the source is still in input/."""
    src = folders.input_dir / "report.pdf"
    src.write_bytes(b"the whole file")
    doc_id = uuid.uuid4()
    partial = folders.failed_dir / f"{doc_id}_report.pdf"
    partial.write_bytes(b"the wh")
    _add(
        db,
        id=doc_id,
        original_name="report.pdf",
        file_path=str(partial),
        content_sha256=sha256_file(src),
    )

    with capture_logs() as logs:
        _reconcile(db, folders)

    assert src.read_bytes() == b"the whole file"
    assert partial.read_bytes() == b"the wh"
    blocked = events(logs, "move_blocked")
    assert blocked and blocked[0]["log_level"] == "error"
    assert blocked[0]["source"] == str(src)
    assert blocked[0]["target"] == str(partial)
    # The row now says where the file really is, so the next scan neither loses nor
    # re-registers it, and every tick retries the move.
    assert doc_row(db, doc_id)["file_path"] == str(src)
    assert len(all_rows(db)) == 1


def test_reconcile_logs_missing_file(db: Engine, folders: Settings) -> None:
    gone = folders.processed_dir / "x_gone.pdf"
    doc_id = _add(db, status="success", asx_announcement_id="02791234", file_path=str(gone))
    with capture_logs() as logs:
        assert _reconcile(db, folders) == 0
    missing = events(logs, "document_file_missing")
    assert [e["document_id"] for e in missing] == [str(doc_id)]
    assert missing[0]["log_level"] == "error"
    assert missing[0]["file_path"] == str(gone)


def test_reconcile_removes_source_left_after_a_finished_copy(db: Engine, folders: Settings) -> None:
    """The copy fallback finished (target complete) but the process died before unlink."""
    src = folders.input_dir / "report.pdf"
    src.write_bytes(b"the whole file")
    doc_id = uuid.uuid4()
    target = folders.failed_dir / f"{doc_id}_report.pdf"
    target.write_bytes(b"the whole file")
    _add(
        db,
        id=doc_id,
        original_name="report.pdf",
        file_path=str(target),
        content_sha256=sha256_file(src),
    )

    with capture_logs() as logs:
        _reconcile(db, folders)

    assert not src.exists()
    assert target.read_bytes() == b"the whole file"
    assert len(all_rows(db)) == 1  # no phantom row
    assert doc_row(db, doc_id)["file_path"] == str(target)
    assert events(logs, "leftover_copy_removed")


def test_reconcile_ignores_placeholder_files(db: Engine, folders: Settings) -> None:
    """The folders ship with a `.gitkeep`; it is not an orphan."""
    for folder in (folders.input_dir, folders.processed_dir, folders.failed_dir):
        (folder / ".gitkeep").write_bytes(b"")
    with capture_logs() as logs:
        _reconcile(db, folders)
    assert events(logs, "orphan_file") == []


def test_reconcile_registers_an_identical_file_newer_than_the_target(
    db: Engine, folders: Settings
) -> None:
    """A leftover existed before its copy; a file newer than the target is a re-drop."""
    doc_id = uuid.uuid4()
    target = folders.failed_dir / f"{doc_id}_report.pdf"
    target.write_bytes(b"the whole file")
    time.sleep(0.05)
    src = folders.input_dir / "report.pdf"
    src.write_bytes(b"the whole file")  # dropped after the target was written
    _add(
        db,
        id=doc_id,
        original_name="report.pdf",
        file_path=str(target),
        content_sha256=sha256_file(src),
    )
    _reconcile(db, folders)
    assert src.exists()  # left for the scan, which records it


@pytest.mark.parametrize("status", ["success", "failed"])
@pytest.mark.parametrize("found_in", ["processed", "failed"])
def test_reconcile_files_a_found_pdf_by_the_row_s_status(
    db: Engine, folders: Settings, status: str, found_in: str
) -> None:
    """The row names a file in input/ that is gone. The PDF is in one of the two final folders,
    and it must never go back to input/, where it would be registered again."""
    doc_id = uuid.uuid4()
    name = f"{doc_id}_a.pdf"
    found = (folders.processed_dir if found_in == "processed" else folders.failed_dir) / name
    found.write_bytes(b"pdf")
    _add(
        db,
        id=doc_id,
        status=status,
        asx_announcement_id="02791234",
        file_path=str(folders.input_dir / "a.pdf"),
        content_sha256=sha256_file(found),
    )
    assert _reconcile(db, folders) == 1
    right = (folders.processed_dir if status == "success" else folders.failed_dir) / name
    assert doc_row(db, doc_id)["file_path"] == str(right)
    assert right.read_bytes() == b"pdf" and names(folders.input_dir) == []
    assert len(names(folders.processed_dir)) + len(names(folders.failed_dir)) == 1
    assert _reconcile(db, folders) == 0


# --- another process is moving the same file ---


def _filed_row(db: Engine, folders: Settings, content: bytes) -> tuple[uuid.UUID, Path, Path]:
    """A saved row that names its final path; its PDF is still in input/."""
    doc_id = uuid.uuid4()
    src = folders.input_dir / "a.pdf"
    src.write_bytes(content)
    target = folders.processed_dir / f"{doc_id}_a.pdf"
    _add(
        db,
        id=doc_id,
        status="success",
        asx_announcement_id="02791234",
        file_path=str(target),
        content_sha256=sha256_file(src),
    )
    return doc_id, src, target


@contextmanager
def _slow_copy_elsewhere(
    db: Engine, doc_id: uuid.UUID, src: Path, dest: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], None]]:
    """Another process copies the PDF between two mounts and is half way. Call the yielded
    function to let it finish."""

    def link(_src: Any, target: Any) -> None:
        if Path(target).exists():
            raise FileExistsError(errno.EEXIST, "exists")
        raise OSError(errno.EXDEV, "cross-device")

    half, go_on = threading.Event(), threading.Event()
    copy = shutil.copyfileobj

    def slow(r: Any, w: Any, n: int = 0) -> None:
        w.write(r.read(10))
        w.flush()
        half.set()
        assert go_on.wait(10)
        copy(r, w)

    def other() -> None:
        with db.connect() as conn:
            complete_move(conn, doc_id, src, dest)

    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(shutil, "copyfileobj", slow)
    thread = threading.Thread(target=other)
    thread.start()

    def finish() -> None:
        go_on.set()
        thread.join(10)
        assert not thread.is_alive()

    try:
        assert half.wait(10)
        yield finish
    finally:
        finish()


@pytest.mark.parametrize("by", ["worker", "scan"])
def test_a_copy_under_way_in_another_process_ends_with_the_right_path(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    doc_id, src, target = _filed_row(db, folders, b"x" * 1000)
    with (
        _slow_copy_elsewhere(db, doc_id, src, folders.processed_dir, monkeypatch) as finish,
        db.connect() as conn,
    ):
        if by == "worker":
            assert complete_move(conn, doc_id, src, folders.processed_dir) is None
        else:
            assert finish_stranded_input(conn, folders, src)
        assert retry_moves(conn, folders, missing=set()) == 0  # the same tick: not done yet
        assert doc_row(db, doc_id)["file_path"] == str(src)  # true for now
        finish()
        with capture_logs() as logs:
            assert retry_moves(conn, folders, missing=set()) == 1  # the next tick
    assert not src.exists() and target.read_bytes() == b"x" * 1000
    assert [r["file_path"] for r in all_rows(db)] == [str(target)]
    assert not [e for e in logs if e["log_level"] == "error"]


@pytest.mark.parametrize("partial", [True, False], ids=["after hashing", "while hashing"])
@pytest.mark.parametrize("by", ["worker", "scan"])
def test_a_source_removed_while_it_is_compared(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch, by: str, partial: bool
) -> None:
    """The other process finishes at that very moment."""
    doc_id, src, target = _filed_row(db, folders, b"x" * 1000)
    target.write_bytes(b"x" * (500 if partial else 1000))
    compare = reconcile_module._is_same_content

    def finished_meanwhile(a: Path, b: Path) -> bool:
        same = compare(a, b) if partial else False
        target.write_bytes(b"x" * 1000)
        src.unlink(missing_ok=True)
        return same if partial else compare(a, b)

    monkeypatch.setattr(reconcile_module, "_is_same_content", finished_meanwhile)
    with db.connect() as conn, capture_logs() as logs:
        if by == "worker":
            assert complete_move(conn, doc_id, src, folders.processed_dir) == target
        else:
            assert finish_stranded_input(conn, folders, src)
    assert doc_row(db, doc_id)["file_path"] == str(target)
    assert events(logs, "move_already_made") and not events(logs, "move_blocked")


@pytest.mark.parametrize("at_target", [None, b"other bytes"])
def test_a_truly_missing_file_is_reported_once(
    db: Engine, folders: Settings, at_target: bytes | None
) -> None:
    doc_id = uuid.uuid4()
    gone = folders.input_dir / "a.pdf"
    _add(db, id=doc_id, status="success", asx_announcement_id="1", file_path=str(gone))
    if at_target is not None:
        (folders.processed_dir / f"{doc_id}_a.pdf").write_bytes(at_target)
    missing: set[uuid.UUID] = set()
    with db.connect() as conn, capture_logs() as logs:
        for _ in range(3):
            assert retry_moves(conn, folders, missing=missing) == 0
    (line,) = events(logs, "document_file_missing")
    assert (line["document_id"], line["log_level"]) == (str(doc_id), "error")
    assert doc_row(db, doc_id)["file_path"] == str(gone)

    # The file is back: moved if the target is free, and no longer noted as missing.
    gone.write_bytes(b"pdf")
    with db.connect() as conn:
        assert retry_moves(conn, folders, missing=missing) == (at_target is None)
    assert missing == set()


def test_a_missing_file_is_reported_once_at_start_and_not_by_the_ticks(
    db: Engine, folders: Settings
) -> None:
    _add(db, status="success", asx_announcement_id="1", file_path=str(folders.input_dir / "a.pdf"))
    worker = Worker(folders, db, fake_summarise)
    with capture_logs() as logs:
        worker.startup()
        worker.tick()
        worker.tick()
    assert len(events(logs, "document_file_missing")) == 1
