"""Startup reconcile: every crash window between "row committed" and "file moved" is repaired."""

import errno
import hashlib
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
from sqlalchemy import Engine, insert, update
from structlog.testing import capture_logs
from tests.fixtures.pdfs import make_text_pdf
from tests.pipeline.helpers import all_rows, doc_row, events, names

from pdfsum.config import Settings
from pdfsum.db.documents import Claimed
from pdfsum.db.schema import documents
from pdfsum.pdf.tools import PdfUnreadable
from pdfsum.pipeline import reconcile as reconcile_module
from pdfsum.pipeline import register as register_module
from pdfsum.pipeline import worker as worker_module
from pdfsum.pipeline.files import holds, sha256_file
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
    failed_id = _add(
        db,
        status="failed",
        file_path=str(stuck),
        last_error="no_announcement_id",
        content_sha256=sha256_file(stuck),
    )
    dup_id = _add(
        db,
        status="duplicate",
        original_name="copy.pdf",
        file_path=str(dup),
        content_sha256=sha256_file(dup),
    )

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
    doc_id = _add(db, status="failed", file_path=str(stuck), content_sha256=sha256_file(stuck))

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
            complete_move(conn, doc_id, src, dest, sha256_file(src))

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
            sha = sha256_file(src)
            assert complete_move(conn, doc_id, src, folders.processed_dir, sha) is None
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
    sha = sha256_file(src)
    compare = holds

    def finished_meanwhile(path: Path, sha256: str) -> bool:
        same = compare(path, sha256) if partial else False
        target.write_bytes(b"x" * 1000)
        src.unlink(missing_ok=True)
        monkeypatch.setattr(reconcile_module, "holds", compare)
        return same

    monkeypatch.setattr(reconcile_module, "holds", finished_meanwhile)
    with db.connect() as conn, capture_logs() as logs:
        if by == "worker":
            assert complete_move(conn, doc_id, src, folders.processed_dir, sha) == target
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
    own = hashlib.sha256(b"pdf").hexdigest()
    _add(
        db,
        id=doc_id,
        status="success",
        asx_announcement_id="1",
        file_path=str(gone),
        content_sha256=own,
    )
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


# --- a file belongs to a row only if its content is the row's ---

NAME = "BHP_02791234.pdf"


def _finished_row_at(
    db: Engine, path: Path, content: bytes, *, asx_id: str | None, status: str = "success"
) -> uuid.UUID:
    return _add(
        db,
        status=status,
        asx_announcement_id=asx_id,
        original_name=path.name,
        file_path=str(path),
        content_sha256=hashlib.sha256(content).hexdigest(),
    )


@pytest.mark.parametrize("startup", [False, True], ids=["ticks", "with a start"])
@pytest.mark.parametrize("filed", [False, True], ids=["old PDF lost", "old PDF filed"])
@pytest.mark.parametrize("same_id", [False, True], ids=["free ID", "same ID"])
def test_a_different_pdf_with_the_name_of_a_finished_row(
    db: Engine, folders: Settings, filed: bool, same_id: bool, startup: bool
) -> None:
    """It is a new document, never filed under the old row."""
    src = folders.input_dir / NAME
    old = _finished_row_at(
        db, src, b"old", asx_id="02791234" if same_id else None, status="success"
    )
    old_target = folders.processed_dir / f"{old}_{NAME}"
    if filed:
        old_target.write_bytes(b"old")
    make_text_pdf(src, ["another announcement"])
    new_sha = sha256_file(src)
    worker = Worker(folders, db, fake_summarise)
    with capture_logs() as logs:
        if startup:
            worker.startup()
        for _ in range(3):
            worker.tick()

    (new,) = [r for r in all_rows(db) if r["id"] != old]
    assert new["content_sha256"] == new_sha
    assert sha256_file(Path(new["file_path"])) == new_sha
    if same_id:  # the ID rules, as for any other PDF: the ID is taken
        assert (new["status"], new["last_error"]) == (
            "failed",
            "announcement_id_conflict: 02791234",
        )
    else:
        assert (new["status"], new["asx_announcement_id"]) == ("success", "02791234")
    assert not src.exists()

    assert not events(logs, "move_blocked")
    assert len(events(logs, "document_file_missing")) == (0 if filed else 1)
    if filed:
        assert doc_row(db, old)["file_path"] == str(old_target)
        assert old_target.read_bytes() == b"old"
    else:
        assert not old_target.exists()


def test_two_rows_do_not_keep_the_same_path(db: Engine, folders: Settings) -> None:
    """The new PDF has to wait in input/: the old row then names its own place."""
    src = folders.input_dir / NAME
    old = _finished_row_at(db, src, b"old", asx_id=None)
    make_text_pdf(src, ["another announcement"])
    with db.connect() as conn:
        outcome, new = register_file(conn, src, folders)
        assert outcome is RegisterOutcome.NEW
        assert register_file(conn, src, folders) == (RegisterOutcome.ALREADY_REGISTERED, new)
        with capture_logs() as logs:
            assert retry_moves(conn, folders, missing=set()) == 0
    assert len(events(logs, "document_file_missing")) == 1
    assert doc_row(db, new)["file_path"] == str(src) and src.exists()
    assert doc_row(db, old)["file_path"] == str(folders.processed_dir / f"{old}_{NAME}")


def test_the_same_pdf_dropped_again_is_a_duplicate(db: Engine, folders: Settings) -> None:
    src = make_text_pdf(folders.input_dir / NAME, ["an announcement"])
    content = src.read_bytes()
    worker = Worker(folders, db, fake_summarise)
    worker.tick()
    worker.tick()
    src.write_bytes(content)
    worker.tick()
    worker.tick()
    assert [r["status"] for r in all_rows(db)] == ["success", "duplicate"]
    assert not src.exists() and len(names(folders.processed_dir)) == 2


def test_complete_move_leaves_another_pdf_alone(db: Engine, folders: Settings) -> None:
    doc_id, src, target = _filed_row(db, folders, b"own")
    own = sha256_file(src)
    src.write_bytes(b"swapped after the save")
    with db.connect() as conn, capture_logs() as logs:
        assert complete_move(conn, doc_id, src, folders.processed_dir, own) is None
    assert src.exists() and not target.exists()
    assert doc_row(db, doc_id)["file_path"] == str(target)  # not the other PDF's path
    assert events(logs, "document_file_missing")


def test_a_failed_copy_stays_when_the_file_in_input_is_another_one(
    db: Engine, folders: Settings
) -> None:
    """(c) A retry reset, and then the PDF in input/ was swapped: the old copy is the only one."""
    src = folders.input_dir / NAME
    src.write_bytes(b"swapped")
    doc_id = _finished_row_at(db, src, b"own", asx_id="02791234", status="pending")
    copy = folders.failed_dir / f"{doc_id}_{NAME}"
    copy.write_bytes(b"own")
    with capture_logs() as logs:
        _reconcile(db, folders)
    assert copy.read_bytes() == b"own" and events(logs, "orphan_file")


def test_an_unreadable_file_is_a_failed_move_not_a_missing_file(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = folders.input_dir / NAME
    src.write_bytes(b"own")
    doc_id = _finished_row_at(db, src, b"own", asx_id=None)

    def locked(_path: Path) -> str:
        raise PermissionError("in use")

    monkeypatch.setattr(reconcile_module, "sha256_file", locked)
    with db.connect() as conn, capture_logs() as logs:
        assert retry_moves(conn, folders, missing=set()) == 0
    assert events(logs, "move_failed") and not events(logs, "document_file_missing")
    assert doc_row(db, doc_id)["file_path"] == str(src)


# --- the reviewer's sequences ---


def _worker(db: Engine, folders: Settings) -> Worker:
    return Worker(folders, db, fake_summarise)


def _contents(folders: Settings) -> dict[str, Path]:
    return {
        sha256_file(p): p
        for folder in (folders.input_dir, folders.processed_dir, folders.failed_dir)
        for p in folder.iterdir()
    }


def test_a_retry_reset_does_not_delete_another_pdf(db: Engine, folders: Settings) -> None:
    """A failed row names input/X.pdf. Its PDF comes back under another name, and a different
    PDF called X.pdf arrives just before the scan that registers it."""
    x = make_text_pdf(folders.input_dir / NAME, ["the original"])
    data = x.read_bytes()
    worker = _worker(db, folders)
    worker._discover()
    worker._discover()
    x.unlink()
    worker.tick()
    assert all_rows(db)[0]["last_error"] == "file_missing"
    (folders.input_dir / "02791234.pdf").write_bytes(data)
    worker.tick()
    make_text_pdf(x, ["a different document"])
    new = sha256_file(x)
    with capture_logs() as logs:
        for _ in range(3):
            worker.tick()
    assert new in _contents(folders)
    assert events(logs, "old_copy_kept")
    assert new in {r["content_sha256"] for r in all_rows(db)}


def test_a_copy_that_stalled_is_summarised_once_it_is_whole(db: Engine, folders: Settings) -> None:
    x = make_text_pdf(folders.input_dir / NAME, ["whole document"])
    whole = x.read_bytes()
    x.write_bytes(whole[:300])
    worker = _worker(db, folders)
    worker._discover()
    worker._discover()
    x.write_bytes(whole)
    for _ in range(3):
        worker.tick()
    half, done = all_rows(db)
    assert (half["status"], half["last_error"]) == ("failed", "file_changed: 02791234")
    assert half["asx_announcement_id"] is None
    assert (done["status"], done["asx_announcement_id"]) == ("success", "02791234")
    assert Path(done["file_path"]).read_bytes() == whole


@pytest.mark.parametrize("lost", ["file_missing", "file_changed"])
def test_the_right_pdf_is_retried_at_its_first_drop(
    db: Engine, folders: Settings, lost: str
) -> None:
    x = make_text_pdf(folders.input_dir / NAME, ["right"])
    right = x.read_bytes()
    worker = _worker(db, folders)
    worker._discover()
    worker._discover()
    x.unlink()
    if lost == "file_changed":
        x.write_bytes(b"not a pdf")
        _process_only(worker)
        x.unlink()
    else:
        worker.tick()
    (row,) = all_rows(db)
    assert row["status"] == "failed" and row["last_error"].startswith(lost)
    x.write_bytes(right)
    for _ in range(3):
        worker.tick()
    (row,) = all_rows(db)
    assert (row["status"], row["asx_announcement_id"]) == ("success", "02791234")
    assert Path(row["file_path"]).read_bytes() == right and not x.exists()
    assert names(folders.failed_dir) == []


def _process_only(worker: Worker) -> None:
    """A tick that ends before its next scan would see the other file."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(worker, "_discover", lambda: None)
        worker.tick()


def test_the_old_row_does_not_take_back_an_id_that_is_in_use(db: Engine, folders: Settings) -> None:
    x = make_text_pdf(folders.input_dir / NAME, ["first"])
    first = x.read_bytes()
    worker = _worker(db, folders)
    worker._discover()
    worker._discover()
    make_text_pdf(x, ["second"])
    for _ in range(3):
        worker.tick()
    assert [r["status"] for r in all_rows(db)] == ["failed", "success"]
    x.write_bytes(first)
    for _ in range(3):
        worker.tick()
    old, second, third = all_rows(db)
    assert old["asx_announcement_id"] is None and second["asx_announcement_id"] == "02791234"
    assert third["last_error"] == "announcement_id_conflict: 02791234"
    assert second["status"] == "success"


# --- a PDF that can be read but not deleted from input/ ---


class Undeletable:
    """``input/`` refuses deletes until ``allowed`` is set."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.allowed = False
        unlink = Path.unlink

        def deny(path: Path, missing_ok: bool = False) -> None:
            if path.parent == folder and not self.allowed:
                raise PermissionError(errno.EACCES, "denied", str(path))
            unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", deny)


@pytest.fixture(params=["copy", "hard link"])
def stuck(
    request: pytest.FixtureRequest, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> Undeletable:
    if request.param == "copy":

        def no_link(*_a: object) -> None:
            raise OSError(errno.EXDEV, "cross-device")

        monkeypatch.setattr(os, "link", no_link)
    return Undeletable(folders.input_dir, monkeypatch)


def _drop_for(db: Engine, folders: Settings, ending: str) -> tuple[Path, Path]:
    """A PDF that will end this way, and the folder it belongs in."""
    if ending == "success":
        return make_text_pdf(folders.input_dir / NAME, ["x"]), folders.processed_dir
    if ending == "no ID":
        return make_text_pdf(folders.input_dir / "report.pdf", ["x"]), folders.failed_dir
    if ending == "corrupt":
        path = folders.input_dir / NAME
        path.write_bytes(b"not a pdf")
        return path, folders.failed_dir
    path = make_text_pdf(folders.input_dir / NAME, ["x"])
    _add(
        db,
        status="success",
        asx_announcement_id="02790000",
        original_name="first.pdf",
        file_path=str(path.parent.parent / "first.pdf"),
        content_sha256=sha256_file(path),
    )
    path.parent.parent.joinpath("first.pdf").write_bytes(path.read_bytes())
    return path, folders.processed_dir


@pytest.mark.parametrize("restart", [False, True], ids=["one worker", "restarts"])
@pytest.mark.parametrize("ending", ["success", "no ID", "corrupt", "duplicate"])
def test_an_undeletable_pdf_stays_one_row_and_one_copy(
    db: Engine, folders: Settings, stuck: Undeletable, ending: str, restart: bool
) -> None:
    src, folder = _drop_for(db, folders, ending)
    before = len(all_rows(db))
    content = src.read_bytes()
    worker = _worker(db, folders)
    worker.startup()
    with capture_logs() as logs:
        for n in range(10):
            if restart and n in (4, 7):
                worker = _worker(db, folders)
                worker.startup()
            worker.tick()  # never raises, so the judge gets its turn
    row = all_rows(db)[-1]
    assert len(all_rows(db)) == before + 1
    assert names(folder) == [f"{row['id']}_{src.name}"]
    assert Path(row["file_path"]).read_bytes() == content  # what retry, rerun and the judge read
    told = events(logs, "source_not_removed")
    assert len(told) == (3 if restart else 1)  # once for each worker
    assert told[0]["log_level"] == "error"
    assert told[0]["source"] == str(src) and told[0]["target"] == str(folder / names(folder)[0])
    assert "delete" in told[0]["hint"]
    assert not events(logs, "orphan_file") and not events(logs, "move_blocked")

    stuck.allowed = True
    worker.tick()
    assert not src.exists()
    assert all_rows(db)[-1]["file_path"] == str(folder / names(folder)[0])
    assert len(all_rows(db)) == before + 1 and len(names(folder)) == 1


def test_a_person_may_delete_the_stuck_pdf(
    db: Engine, folders: Settings, stuck: Undeletable
) -> None:
    src, folder = _drop_for(db, folders, "success")
    worker = _worker(db, folders)
    for _ in range(3):
        worker.tick()
    stuck.allowed = True
    src.unlink()
    worker.tick()
    (row,) = all_rows(db)
    assert row["file_path"] == str(folder / names(folder)[0])


def test_a_leftover_that_cannot_be_deleted_at_start_is_not_registered_again(
    db: Engine, folders: Settings, stuck: Undeletable
) -> None:
    """The worker died after the copy, and only then the folder became read-only."""
    doc_id, src, target = _filed_row(db, folders, b"x" * 1000)
    target.write_bytes(src.read_bytes())
    worker = _worker(db, folders)
    with capture_logs() as logs:
        worker.startup()
        for _ in range(3):
            worker.tick()
    assert [r["id"] for r in all_rows(db)] == [doc_id]
    assert names(folders.processed_dir) == [target.name]
    assert len(events(logs, "source_not_removed")) == 1


@pytest.mark.parametrize("ending", ["success", "corrupt"])
def test_a_stuck_document_can_be_done_again(
    db: Engine, folders: Settings, stuck: Undeletable, ending: str
) -> None:
    """``retry`` of a failed one, ``rerun`` of a held one."""
    _, folder = _drop_for(db, folders, ending)
    worker = _worker(db, folders)
    for _ in range(3):
        worker.tick()
    with db.begin() as c:
        c.execute(update(documents).values(status="pending", attempts=0, last_error=None))
    for _ in range(3):
        worker.tick()
    (row,) = all_rows(db)
    assert row["status"] == ("success" if ending == "success" else "failed")
    assert len(names(folder)) == 1


def test_a_start_warns_when_input_is_read_only(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.access
    monkeypatch.setattr(
        os, "access", lambda p, mode: Path(p) != folders.input_dir and real(p, mode)
    )
    with capture_logs() as logs:
        _worker(db, folders).startup()
    (line,) = events(logs, "input_not_writable")
    assert line["log_level"] == "warning" and line["folder"] == str(folders.input_dir)


# --- a damaged PDF gives up its announcement ID ---


def _ticks(worker: Worker, src: Path, content: bytes, n: int = 3) -> None:
    src.write_bytes(content)
    for _ in range(n):
        worker.tick()


def _whole(folders: Settings) -> bytes:
    path = make_text_pdf(folders.input_dir.parent / "whole.pdf", ["whole document"])
    return path.read_bytes()


def _states(db: Engine) -> list[tuple[str, str | None, str | None]]:
    return [(r["status"], r["asx_announcement_id"], r["last_error"]) for r in all_rows(db)]


DAMAGED = ("failed", None, "corrupt: 02791234")
CONFLICT = ("failed", None, "announcement_id_conflict: 02791234")
GOOD = ("success", "02791234", None)


def test_a_good_copy_after_damaged_ones_is_summarised(db: Engine, folders: Settings) -> None:
    whole, src = _whole(folders), folders.input_dir / NAME
    worker = _worker(db, folders)
    _ticks(worker, src, whole[:300])
    _ticks(worker, src, whole[:400])
    _ticks(worker, src, whole)
    assert _states(db) == [DAMAGED, DAMAGED, GOOD]
    assert len(names(folders.failed_dir)) == 2  # the damaged ones stay there
    # The same damaged bytes again: the ID is taken now.
    _ticks(worker, src, whole[:300])
    assert _states(db) == [DAMAGED, DAMAGED, GOOD, CONFLICT]


def test_the_same_damaged_pdf_again_fails_again(db: Engine, folders: Settings) -> None:
    whole, src = _whole(folders), folders.input_dir / NAME
    worker = _worker(db, folders)
    _ticks(worker, src, whole[:300])
    with capture_logs() as logs:
        _ticks(worker, src, whole[:300], n=5)
    assert _states(db) == [DAMAGED]
    assert len(events(logs, "document_failed")) == 1  # no loop
    assert len(names(folders.failed_dir)) == 1
    _ticks(worker, src, whole)
    assert _states(db) == [DAMAGED, GOOD]


def test_a_pdf_without_pages_gives_up_its_id_too(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_pages(_path: Path) -> int:
        raise PdfUnreadable("no_pages")

    monkeypatch.setattr(worker_module, "page_count", no_pages)
    _ticks(_worker(db, folders), folders.input_dir / NAME, _whole(folders))
    assert _states(db) == [("failed", None, "no_pages: 02791234")]


def test_a_real_document_that_failed_keeps_its_id(db: Engine, folders: Settings) -> None:
    """Too long, but a document: another PDF with its ID is a conflict."""
    folders.max_pages = 1
    long = make_text_pdf(folders.input_dir.parent / "long.pdf", ["1", "2"]).read_bytes()
    src = folders.input_dir / NAME
    worker = _worker(db, folders)
    _ticks(worker, src, long)
    _ticks(worker, src, _whole(folders))
    assert _states(db) == [("failed", "02791234", "too_many_pages"), CONFLICT]


def test_a_damaged_pdf_keeps_its_id_while_it_has_not_ended(db: Engine, folders: Settings) -> None:
    """A stop gives the document back, whatever went wrong with it."""
    src = folders.input_dir / NAME
    src.write_bytes(_whole(folders)[:300])
    worker = _worker(db, folders)
    worker._discover()
    worker._discover()
    worker._cutoff.cut()
    worker.tick()
    assert _states(db) == [("pending", "02791234", None)]


def test_a_pdf_found_damaged_while_summarising_gives_up_its_id_only_at_the_end(
    db: Engine, folders: Settings
) -> None:
    def breaks(claimed: Claimed, pdf_path: Path, n_pages: int) -> worker_module.SavedSummary:
        raise PdfUnreadable("corrupt", "page 2 cannot be rendered")

    folders.max_attempts = 2
    (folders.input_dir / NAME).write_bytes(_whole(folders))
    worker = _worker(db, folders)
    worker.summarise = breaks
    seen = []
    for _ in range(4):
        worker.tick()
        seen += [(r["status"], r["asx_announcement_id"]) for r in all_rows(db)]
    assert ("pending", "02791234") in seen  # tried again: still its ID
    assert _states(db) == [DAMAGED] and all_rows(db)[0]["attempts"] == 2


def test_a_good_copy_that_came_too_early_is_named_in_the_log(db: Engine, folders: Settings) -> None:
    """Both dropped together: the good one was refused, because the damaged one had the ID."""
    whole = _whole(folders)
    worker = _worker(db, folders)
    (folders.input_dir / NAME).write_bytes(whole[:300])
    (folders.input_dir / f"good_{NAME}").write_bytes(whole)
    worker._discover()
    with capture_logs() as logs:
        worker.tick()
    assert sorted(_states(db)) == sorted([DAMAGED, CONFLICT])
    (line,) = events(logs, "refused_pdf_can_be_dropped_again")
    (refused,) = [r for r in all_rows(db) if r["last_error"] == CONFLICT[2]]
    assert line["log_level"] == "warning" and line["asx_announcement_id"] == "02791234"
    assert line["document_id"] == str(refused["id"]) and line["file"] == refused["file_path"]
    assert "input/" in line["hint"]
    _ticks(worker, folders.input_dir / f"good_{NAME}", whole)
    assert sorted(_states(db)) == sorted([DAMAGED, GOOD])


def test_the_duplicates_of_a_damaged_pdf_give_up_their_ids_too(
    db: Engine, folders: Settings
) -> None:
    """They hold the same damaged bytes, so a good copy must be able to take the ID."""
    whole, src = _whole(folders), folders.input_dir / NAME
    other = folders.input_dir / "BHP_02795555.pdf"
    worker = _worker(db, folders)
    src.write_bytes(whole[:300])
    other.write_bytes(whole[:300])
    worker._discover()
    worker._discover()
    assert sorted(str(r["asx_announcement_id"]) for r in all_rows(db)) == ["02791234", "02795555"]
    worker.tick()
    assert [r["asx_announcement_id"] for r in all_rows(db)] == [None, None]
    _ticks(worker, other, whole)
    assert _states(db)[-1] == ("success", "02795555", None)


# --- one bad file does not stop the start ---


def test_a_row_whose_path_cannot_be_looked_up_does_not_stop_the_start(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = _add(db, file_path=str(folders.failed_dir / "too-long.pdf"), original_name="too-long.pdf")
    doc_id, src, _ = _filed_row(db, folders, b"x")
    lost = _add(db, status="success", file_path=str(folders.failed_dir / "lost.pdf"))
    exists = Path.exists

    def look(path: Path, **kw: Any) -> bool:
        if "too-long" in path.name:
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(path))
        return exists(path, **kw)

    monkeypatch.setattr(Path, "exists", look)
    with capture_logs() as logs:
        _worker(db, folders).startup()
    (line,) = events(logs, "reconcile_row_failed")
    assert line["document_id"] == str(bad) and line["log_level"] == "error"
    assert [e["document_id"] for e in events(logs, "document_file_missing")] == [str(lost)]
    assert not src.exists() and Path(doc_row(db, doc_id)["file_path"]).exists()


def test_a_move_that_cannot_be_looked_up_does_not_stop_the_others(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add(db, file_path=str(folders.input_dir / "too-long.pdf"), original_name="too-long.pdf")
    (folders.input_dir / "too-long.pdf").write_bytes(b"another PDF")
    src = folders.input_dir / "b.pdf"
    src.write_bytes(b"b")
    good = _add(db, file_path=str(src), original_name="b.pdf", content_sha256=sha256_file(src))
    exists = Path.exists

    def look(path: Path, **kw: Any) -> bool:
        if path.parent == folders.failed_dir and "too-long" in path.name:
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(path))
        return exists(path, **kw)

    monkeypatch.setattr(Path, "exists", look)
    with db.connect() as conn, capture_logs() as logs:
        assert retry_moves(conn, folders) == 1
    assert len(events(logs, "move_failed")) == 1
    assert Path(doc_row(db, good)["file_path"]).parent == folders.failed_dir
