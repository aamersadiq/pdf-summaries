"""The worker loop end to end, with a scripted summariser and a real Postgres."""

import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Engine, text, update
from structlog.testing import capture_logs
from tests.fixtures.pdfs import (
    make_corrupt_pdf,
    make_encrypted_pdf,
    make_owner_only_aes_pdf,
    make_text_pdf,
)
from tests.pipeline.helpers import all_rows, doc_row, events, names

from pdfsum.cli import _cannot_retry
from pdfsum.config import Settings
from pdfsum.db import documents as repo
from pdfsum.db.documents import Claimed
from pdfsum.db.schema import ReviewState, documents
from pdfsum.llm.base import PermanentLLMError, TransientLLMError
from pdfsum.pdf.tools import PdfUnreadable
from pdfsum.pipeline import worker as worker_module
from pdfsum.pipeline.files import sha256_file
from pdfsum.pipeline.register import register_file
from pdfsum.pipeline.worker import SavedSummary, Worker, fake_summarise
from pdfsum.tracing.tracer import TraceHandle

pytestmark = pytest.mark.integration

ID = "02791234"


class Scripted:
    """A summariser that records its calls and does what the test says."""

    def __init__(self, action: Callable[[Claimed, Path, int], SavedSummary] = fake_summarise):
        self.action = action
        self.calls: list[tuple[Claimed, Path, int]] = []

    def __call__(self, claimed: Claimed, pdf_path: Path, n_pages: int) -> SavedSummary:
        self.calls.append((claimed, pdf_path, n_pages))
        return self.action(claimed, pdf_path, n_pages)


def repo_row(engine: Engine, document_id: UUID) -> Any:
    with engine.connect() as c:
        return repo.find_by_id(c, document_id)


def _raise(exc: Exception) -> Callable[[Claimed, Path, int], SavedSummary]:
    def action(_c: Claimed, _p: Path, _n: int) -> SavedSummary:
        raise exc

    return action


def _drop_pdf(settings: Settings, name: str, pages: int = 2) -> Path:
    return make_text_pdf(settings.input_dir / name, [f"{name} page {i}" for i in range(pages)])


def _only_row(engine: Engine) -> Any:
    rows = all_rows(engine)
    assert len(rows) == 1, rows
    return rows[0]


def _settle(worker: Worker) -> None:
    """The first scan only notes each file; the next one (0 s later here) finds it stable."""
    assert worker.tick() == 0


def test_tick_processes_stable_pdf_end_to_end(db: Engine, folders: Settings) -> None:
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf", pages=3)
    summarise = Scripted()
    worker = Worker(folders, db, summarise)
    _settle(worker)

    assert worker.tick() == 1

    row = _only_row(db)
    target = folders.processed_dir / f"{row['id']}_{pdf.name}"
    assert row["status"] == "success"
    assert row["file_path"] == str(target)
    assert row["page_count"] == 3
    assert row["asx_announcement_id"] == ID
    assert row["model"] == "fake"
    assert row["summary_markdown"].startswith("# ")
    assert row["completed_at"] is not None
    assert target.exists() and not pdf.exists()
    assert len(summarise.calls) == 1
    assert summarise.calls[0][1] == pdf
    assert summarise.calls[0][2] == 3


def test_fake_summary_is_saved_pending_review_and_not_published(
    db: Engine, folders: Settings
) -> None:
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, Scripted())
    _settle(worker)

    assert worker.tick() == 1

    row = _only_row(db)
    assert row["status"] == "success"
    assert row["review_state"] == "pending_review"
    assert row["is_published"] is False
    assert [r["check"] for r in row["review_reasons"]] == ["fake_summary"]
    assert not pdf.exists()
    assert (folders.processed_dir / f"{row['id']}_{pdf.name}").exists()


def test_unstable_file_is_left_alone(db: Engine, folders: Settings) -> None:
    folders.file_stable_seconds = 10
    clock = iter([100.0, 105.0])
    worker = Worker(folders, db, Scripted(), clock=lambda: next(clock))
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    assert worker.tick() == 0
    assert worker.tick() == 0  # only 5 s later
    assert all_rows(db) == []


def test_encrypted_pdf_fails_without_calling_summariser(db: Engine, folders: Settings) -> None:
    pdf = make_encrypted_pdf(folders.input_dir / f"BHP_{ID}.pdf")
    summarise = Scripted()
    worker = Worker(folders, db, summarise)
    _settle(worker)

    worker.tick()

    row = _only_row(db)
    assert row["status"] == "failed"
    assert (row["last_error"], row["asx_announcement_id"]) == (f"encrypted: {ID}", None)
    assert row["attempts"] == 1  # failed at once, not after 3 tries
    assert summarise.calls == []
    assert row["file_path"] == str(folders.failed_dir / f"{row['id']}_{pdf.name}")
    assert names(folders.failed_dir) == [f"{row['id']}_{pdf.name}"]


def test_owner_only_aes_pdf_is_summarised(db: Engine, folders: Settings) -> None:
    pdf = make_owner_only_aes_pdf(folders.input_dir / f"BHP_{ID}.pdf")
    summarise = Scripted()
    worker = Worker(folders, db, summarise)
    _settle(worker)

    assert worker.tick() == 1

    row = _only_row(db)
    assert row["status"] == "success"
    assert row["page_count"] == 1
    assert len(summarise.calls) == 1
    assert row["file_path"] == str(folders.processed_dir / f"{row['id']}_{pdf.name}")


def test_corrupt_pdf_fails_at_once(db: Engine, folders: Settings) -> None:
    make_corrupt_pdf(folders.input_dir / f"BHP_{ID}.pdf")
    summarise = Scripted()
    worker = Worker(folders, db, summarise)
    _settle(worker)
    worker.tick()
    row = _only_row(db)
    assert (row["status"], row["last_error"], row["attempts"]) == ("failed", f"corrupt: {ID}", 1)
    assert row["asx_announcement_id"] is None
    assert summarise.calls == []


def test_pdf_over_max_pages_fails_at_once_without_summarising(
    db: Engine, folders: Settings
) -> None:
    folders.max_pages = 10
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf", pages=11)
    summarise = Scripted()
    worker = Worker(folders, db, summarise)
    _settle(worker)

    with capture_logs() as logs:
        worker.tick()

    row = _only_row(db)
    assert (row["status"], row["last_error"], row["attempts"]) == ("failed", "too_many_pages", 1)
    assert summarise.calls == []
    assert row["file_path"] == str(folders.failed_dir / f"{row['id']}_{pdf.name}")
    assert names(folders.failed_dir) == [f"{row['id']}_{pdf.name}"]
    assert not pdf.exists()
    too_long = [e for e in logs if e["event"] == "document_too_long"]
    assert len(too_long) == 1
    assert (too_long[0]["pages"], too_long[0]["max_pages"]) == (11, 10)


def test_pdf_with_exactly_max_pages_is_summarised(db: Engine, folders: Settings) -> None:
    folders.max_pages = 10
    _drop_pdf(folders, f"BHP_{ID}.pdf", pages=10)
    summarise = Scripted()
    worker = Worker(folders, db, summarise)
    _settle(worker)

    assert worker.tick() == 1

    row = _only_row(db)
    assert row["status"] == "success"
    assert row["page_count"] == 10
    assert len(summarise.calls) == 1


def test_retry_after_raising_max_pages_summarises_the_long_pdf(
    db: Engine, folders: Settings
) -> None:
    folders.max_pages = 10
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf", pages=11)
    worker = Worker(folders, db, Scripted())
    _settle(worker)
    worker.tick()
    row = _only_row(db)
    assert row["last_error"] == "too_many_pages"

    folders.max_pages = 11
    with db.begin() as c:
        assert repo.reset_for_retry(c, row["id"])
    summarise = Scripted()
    worker.summarise = summarise
    worker.tick()

    row = doc_row(db, row["id"])
    assert row["status"] == "success"
    assert row["page_count"] == 11
    assert len(summarise.calls) == 1
    assert row["file_path"] == str(folders.processed_dir / f"{row['id']}_{pdf.name}")


def test_transient_error_retries_then_fails_after_3(db: Engine, folders: Settings) -> None:
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf")
    summarise = Scripted(_raise(TransientLLMError("rate limited")))
    worker = Worker(folders, db, summarise)
    _settle(worker)

    for attempt in (1, 2):
        assert worker.tick() == 1  # one attempt per tick, never all three at once
        row = _only_row(db)
        assert (row["status"], row["attempts"]) == ("pending", attempt)
        assert pdf.exists()
    worker.tick()

    row = _only_row(db)
    assert row["status"] == "failed"
    assert row["attempts"] == 3
    assert "rate limited" in row["last_error"]
    assert len(summarise.calls) == 3
    assert row["file_path"] == str(folders.failed_dir / f"{row['id']}_{pdf.name}")
    assert Path(row["file_path"]).exists() and not pdf.exists()


def test_permanent_llm_error_fails_at_once(db: Engine, folders: Settings) -> None:
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, Scripted(_raise(PermanentLLMError("refused"))))
    _settle(worker)
    worker.tick()
    row = _only_row(db)
    assert (row["status"], row["attempts"]) == ("failed", 1)
    assert "refused" in row["last_error"]


def test_unexpected_summariser_error_counts_as_an_attempt(db: Engine, folders: Settings) -> None:
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, Scripted(_raise(RuntimeError("bug"))))
    _settle(worker)
    with capture_logs() as logs:
        worker.tick()
    row = _only_row(db)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert "RuntimeError" in row["last_error"]
    assert events(logs, "summarise_crashed")


def test_os_error_reading_pdf_is_transient(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    summarise = Scripted()
    worker = Worker(folders, db, summarise)
    _settle(worker)

    def locked(_path: Path) -> int:
        raise PermissionError(13, "file is locked")

    monkeypatch.setattr(worker_module, "page_count", locked)
    worker.tick()
    row = _only_row(db)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert "file is locked" in row["last_error"]
    assert summarise.calls == []


def test_file_missing_fails_with_file_missing(db: Engine, folders: Settings) -> None:
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf")
    summarise = Scripted()
    worker = Worker(folders, db, summarise)
    _settle(worker)
    real_claim = repo.claim_next

    def claim_then_delete(*args: Any, **kwargs: Any) -> Claimed | None:
        claimed = real_claim(*args, **kwargs)
        if claimed is not None:
            pdf.unlink()  # someone removes the file after the claim
        return claimed

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(repo, "claim_next", claim_then_delete)
        worker.tick()

    row = _only_row(db)
    assert row["status"] == "failed"
    assert row["last_error"] == "file_missing"
    assert row["attempts"] == 1
    assert summarise.calls == []


def test_same_content_saved_meanwhile_becomes_duplicate(db: Engine, folders: Settings) -> None:
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, Scripted())
    _settle(worker)
    # A success row with the same content appears after register (another worker's).
    sha = None

    def save_other_first(claimed: Claimed, path: Path, n: int) -> SavedSummary:
        nonlocal sha
        with db.begin() as c:
            sha = c.execute(
                text("select content_sha256 from documents where id = :i"), {"i": claimed.id}
            ).scalar_one()
            c.execute(
                text(
                    "insert into documents (original_name, file_path, content_sha256, status) "
                    "values ('other.pdf', 'processed/other.pdf', :s, 'success')"
                ),
                {"s": sha},
            )
        return fake_summarise(claimed, path, n)

    worker.summarise = Scripted(save_other_first)
    worker.tick()

    rows = {r["original_name"]: r for r in all_rows(db)}
    mine, other = rows[pdf.name], rows["other.pdf"]
    assert mine["status"] == "duplicate"
    assert mine["duplicate_of"] == other["id"]
    assert mine["file_path"] == str(folders.processed_dir / f"{mine['id']}_{pdf.name}")
    assert Path(mine["file_path"]).exists()


def test_lost_claim_drops_the_work_and_keeps_running(db: Engine, folders: Settings) -> None:
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, Scripted())
    _settle(worker)

    def reclaimed_meanwhile(claimed: Claimed, path: Path, n: int) -> SavedSummary:
        with db.begin() as c:  # another worker took the row over (attempts moved on)
            c.execute(
                update(documents)
                .where(documents.c.id == claimed.id)
                .values(attempts=documents.c.attempts + 1)
            )
        return fake_summarise(claimed, path, n)

    worker.summarise = Scripted(reclaimed_meanwhile)
    with capture_logs() as logs:
        worker.tick()

    row = _only_row(db)
    assert row["status"] == "processing"  # the other worker owns it
    assert pdf.exists()  # nothing moved
    assert events(logs, "claim_lost")


def test_row_failed_inside_claim_has_its_file_moved(db: Engine, folders: Settings) -> None:
    """A pending row with no ID (should not exist) is failed by claim_next; its file is filed."""
    pdf = _drop_pdf(folders, "odd.pdf")
    with db.begin() as c:
        c.execute(
            text(
                "insert into documents (original_name, file_path, content_sha256, status) "
                "values (:n, :p, :s, 'pending')"
            ),
            {"n": pdf.name, "p": str(pdf), "s": sha256_file(pdf)},
        )
    worker = Worker(folders, db, Scripted())
    worker.tick()
    row = _only_row(db)
    assert row["last_error"] == "missing_announcement_id"
    assert row["file_path"] == str(folders.failed_dir / f"{row['id']}_odd.pdf")
    assert names(folders.input_dir) == []


def test_scan_registers_no_id_and_ambiguous_files(db: Engine, folders: Settings) -> None:
    _drop_pdf(folders, "report.pdf")
    _drop_pdf(folders, f"BHP_20261221_{ID}.pdf")
    worker = Worker(folders, db, Scripted())
    _settle(worker)
    worker.tick()
    reasons = sorted(r["last_error"] for r in all_rows(db))
    assert reasons == ["ambiguous_announcement_id", "no_announcement_id"]
    assert names(folders.input_dir) == []
    assert len(names(folders.failed_dir)) == 2


def test_scan_skips_known_paths_without_rehashing(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, Scripted(_raise(TransientLLMError("x"))))
    _settle(worker)
    worker.tick()  # registered; stays in input/ as pending
    calls: list[Path] = []

    def spy(_conn: Any, path: Path, _settings: Settings) -> None:
        calls.append(path)

    monkeypatch.setattr("pdfsum.pipeline.worker.register_file", spy)
    worker.tick()
    assert calls == []


def test_one_bad_file_does_not_stop_the_scan(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = _drop_pdf(folders, "BHP_02790000.pdf")
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    real = register_file

    def flaky(conn: Any, path: Path, settings: Settings) -> Any:
        if path == bad:
            raise PermissionError(13, "denied")
        return real(conn, path, settings)

    monkeypatch.setattr("pdfsum.pipeline.worker.register_file", flaky)
    worker = Worker(folders, db, Scripted())
    _settle(worker)
    with capture_logs() as logs:
        assert worker.tick() == 1
    assert _only_row(db)["asx_announcement_id"] == ID
    assert events(logs, "register_failed")


def test_partial_target_blocks_until_operator_clears_it(db: Engine, folders: Settings) -> None:
    """(e) via the worker: the move is retried every tick and reported, never silent."""
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf")
    content = pdf.read_bytes()
    worker = Worker(folders, db, Scripted())
    _settle(worker)
    real_save = worker_module.Worker._save_and_file

    planted: list[Path] = []

    def plant_then_save(
        self: Worker, claimed: Claimed, trace: TraceHandle, path: Path, n: int, s: Any
    ) -> None:
        target = self.settings.processed_dir / f"{claimed.id}_{path.name}"
        target.write_bytes(b"partial")
        planted.append(target)
        real_save(self, claimed, trace, path, n, s)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(worker_module.Worker, "_save_and_file", plant_then_save)
        with capture_logs() as logs:
            worker.tick()
    row = _only_row(db)
    assert row["status"] == "success"
    assert row["file_path"] == str(pdf)  # says where the file really is
    assert events(logs, "move_blocked")

    with capture_logs() as logs:
        worker.tick()
    assert events(logs, "move_blocked")  # reported again on every tick
    assert len(all_rows(db)) == 1  # never re-registered

    planted[0].unlink()  # the operator removes the partial file
    worker.tick()
    row = _only_row(db)
    assert row["file_path"] == str(planted[0])
    assert planted[0].read_bytes() == content
    assert not pdf.exists()


def test_run_forever_reconciles_before_the_first_scan(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    def reconcile(_conn: Any, _settings: Settings, **_kwargs: Any) -> int:
        order.append("reconcile")
        return 0

    monkeypatch.setattr(worker_module, "reconcile_paths", reconcile)
    stop = threading.Event()
    worker = Worker(folders, db, Scripted())
    real_tick = worker.tick

    def tick() -> int:
        order.append("tick")
        stop.set()
        return real_tick()

    monkeypatch.setattr(worker, "tick", tick)
    worker.run_forever(stop)
    assert order == ["reconcile", "tick"]


def test_run_forever_survives_a_failing_tick(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders.poll_interval_seconds = 0
    stop = threading.Event()
    worker = Worker(folders, db, Scripted())
    ticks = 0

    def tick() -> int:
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            raise RuntimeError("database went away")
        stop.set()
        return 0

    monkeypatch.setattr(worker, "tick", tick)
    with capture_logs() as logs:
        worker.run_forever(stop)
    assert ticks == 2
    assert events(logs, "tick_failed")


def test_process_file_handles_one_file_now(db: Engine, folders: Settings) -> None:
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, Scripted())
    result = worker.process_file(pdf)
    assert result.status == "success"
    assert Path(result.file_path).parent == folders.processed_dir
    assert _only_row(db)["status"] == "success"


def test_retry_moves_success_from_failed_dir_without_renaming_twice(
    db: Engine, folders: Settings
) -> None:
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, Scripted(_raise(PermanentLLMError("no"))))
    _settle(worker)
    worker.tick()
    row = _only_row(db)
    in_failed = Path(row["file_path"])
    assert in_failed.parent == folders.failed_dir

    with db.begin() as c:
        assert repo.reset_for_retry(c, row["id"])
    worker.summarise = Scripted()
    worker.tick()

    row = doc_row(db, row["id"])
    assert row["status"] == "success"
    assert row["file_path"] == str(folders.processed_dir / f"{row['id']}_{pdf.name}")
    assert names(folders.failed_dir) == []


def test_final_failure_of_a_file_already_in_failed_dir_is_not_moved(
    db: Engine, folders: Settings
) -> None:
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, Scripted(_raise(PermanentLLMError("no"))))
    _settle(worker)
    worker.tick()
    doc_id: UUID = _only_row(db)["id"]
    before = doc_row(db, doc_id)["file_path"]
    with db.begin() as c:
        repo.reset_for_retry(c, doc_id)
    worker.tick()
    row = doc_row(db, doc_id)
    assert row["status"] == "failed"
    assert row["file_path"] == before
    assert names(folders.failed_dir) == [Path(before).name]


def test_stop_ends_the_tick_after_the_current_document(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    _drop_pdf(folders, "BHP_02795678.pdf")
    stop = threading.Event()

    def stop_after_first(claimed: Claimed, path: Path, n: int) -> SavedSummary:
        stop.set()  # SIGTERM arrives while the first document is being summarised
        return fake_summarise(claimed, path, n)

    worker = Worker(folders, db, Scripted(stop_after_first))
    _settle(worker)
    worker.stop = stop
    assert worker.tick() == 1
    statuses = sorted(r["status"] for r in all_rows(db))
    assert statuses == ["pending", "success"]  # the second waits for the next start


class _Crash(BaseException):
    """The worker process dies: no handler runs."""


def test_leftover_after_finished_copy_is_removed_on_restart(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I5: the copy fallback finished, then the worker died before removing the source.

    The next start (startup reconcile) removes the leftover; it never becomes a new row.
    """
    pdf = _drop_pdf(folders, "report.pdf")
    content = pdf.read_bytes()
    worker = Worker(folders, db, Scripted())
    _settle(worker)
    real_unlink = Path.unlink

    def die_before_removing_source(self: Path, missing_ok: bool = False) -> None:
        if self == pdf:
            raise _Crash
        real_unlink(self, missing_ok=missing_ok)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("pdfsum.pipeline.files.os.link", _no_link)  # separate bind mounts
        mp.setattr(Path, "unlink", die_before_removing_source)
        with pytest.raises(_Crash):
            worker.tick()  # NO_ID: row committed, target copied, then the crash
    [row] = all_rows(db)
    assert pdf.exists() and Path(row["file_path"]).read_bytes() == content

    restarted = Worker(folders, db, Scripted())
    restarted.startup()
    _settle(restarted)
    restarted.tick()

    assert len(all_rows(db)) == 1
    assert names(folders.input_dir) == []
    assert Path(row["file_path"]).read_bytes() == content


def _no_link(*_a: object, **_k: object) -> None:
    raise OSError(18, "Invalid cross-device link")  # EXDEV


def test_identical_redrop_while_running_is_recorded_as_duplicate(
    db: Engine, folders: Settings
) -> None:
    """A person drops the same file again under the same name: a `duplicate` row, kept."""
    pdf = _drop_pdf(folders, f"BHP_{ID}.pdf")
    content = pdf.read_bytes()
    worker = Worker(folders, db, Scripted())
    _settle(worker)
    worker.tick()
    [first] = all_rows(db)
    assert first["status"] == "success"

    again = folders.input_dir / pdf.name
    again.write_bytes(content)
    _settle(worker)
    worker.tick()

    rows = {r["id"]: r for r in all_rows(db)}
    assert len(rows) == 2
    [dup] = [r for r in rows.values() if r["id"] != first["id"]]
    assert dup["status"] == "duplicate"
    assert dup["duplicate_of"] == first["id"]
    assert Path(dup["file_path"]).read_bytes() == content
    assert names(folders.input_dir) == []


def test_run_forever_clears_an_old_heartbeat_before_starting(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restarted worker that fails at start must not look healthy from its last beat."""
    folders.heartbeat_file = folders.input_dir.parent / "hb"
    folders.heartbeat_file.write_text("")
    worker = Worker(folders, db, Scripted())

    def broken_startup() -> int:
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(worker, "startup", broken_startup)
    with pytest.raises(RuntimeError):
        worker.run_forever(threading.Event())
    assert not folders.heartbeat_file.exists()


def test_heartbeat_written_by_tick_and_while_idle(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders.heartbeat_file = folders.input_dir.parent / "hb"
    folders.poll_interval_seconds = 1
    worker = Worker(folders, db, Scripted())
    stop = threading.Event()
    beats: list[float] = []
    real_beat = worker._beat

    def beat() -> None:
        real_beat()
        beats.append(folders.heartbeat_file.stat().st_mtime)
        if len(beats) >= 3:
            stop.set()

    monkeypatch.setattr(worker, "_beat", beat)
    worker.run_forever(stop)
    assert folders.heartbeat_file.exists()
    assert len(beats) >= 3  # before the tick, after it, and during the idle wait


# --- the check gate fails closed (R51) ---


def _plain(points: list[str], state: ReviewState = ReviewState.not_needed) -> Scripted:
    def action(_c: Claimed, _p: Path, _n: int) -> SavedSummary:
        summary = {
            "headline": "ABC update",
            "announcement_type": "other",
            "key_points": points,
            "key_figures": [],
            "sections": [],
            "is_scanned_or_unreadable": False,
        }
        return SavedSummary(summary, "md", "other", "some-model", "v1", review_state=state)

    return Scripted(action)


def test_saved_summary_defaults_to_pending_review() -> None:
    assert SavedSummary({}, "", "other", "m", "v1").review_state is ReviewState.pending_review


def test_plain_summariser_with_clean_summary_is_checked_and_published(
    db: Engine, folders: Settings
) -> None:
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, _plain(["One fact.", "Two facts.", "Three facts."]))
    _settle(worker)
    assert worker.tick() == 1
    row = _only_row(db)
    assert row["is_published"] is True and row["review_state"] == "not_needed"
    with db.connect() as c:
        n = c.execute(text("select count(*) from eval_results")).scalar_one()
    assert n == 3


def test_plain_summariser_claiming_not_needed_with_wrong_figure_is_held(
    db: Engine, folders: Settings
) -> None:
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(folders, db, _plain(["Revenue was $99m.", "Two facts.", "Three facts."]))
    _settle(worker)
    assert worker.tick() == 1
    row = _only_row(db)
    assert row["is_published"] is False and row["review_state"] == "pending_review"
    assert [r["check"] for r in row["review_reasons"]] == ["numbers"]


def test_plain_summariser_returning_pending_review_is_still_checked(
    db: Engine, folders: Settings
) -> None:
    """The checks decide; a summariser cannot hold or release a summary on its own."""
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    worker = Worker(
        folders, db, _plain(["One fact.", "Two facts.", "Three facts."], ReviewState.pending_review)
    )
    _settle(worker)
    worker.tick()
    assert _only_row(db)["is_published"] is True


def test_model_named_fake_is_always_held_with_the_fake_reason(
    db: Engine, folders: Settings
) -> None:
    """A real summariser misconfigured with model 'fake' must not skip the gate."""
    _drop_pdf(folders, f"BHP_{ID}.pdf")
    clean = _plain(["One fact.", "Two facts.", "Three facts."])

    def action(c: Claimed, p: Path, n: int) -> SavedSummary:
        return replace(clean.action(c, p, n), model="fake", review_state=ReviewState.not_needed)

    worker = Worker(folders, db, Scripted(action))
    _settle(worker)
    assert worker.tick() == 1
    row = _only_row(db)
    assert row["review_state"] == "pending_review" and row["is_published"] is False
    assert [r["check"] for r in row["review_reasons"]] == ["fake_summary"]


@pytest.mark.parametrize("when", ["before the claim", "during the summary"])
def test_a_swapped_pdf_is_never_summarised_under_the_old_hash(
    db: Engine, folders: Settings, when: str
) -> None:
    src = make_text_pdf(folders.input_dir / "BHP_02791234.pdf", ["first"])
    with db.connect() as conn:
        _, doc_id = register_file(conn, src, folders)

    def swap() -> None:
        make_text_pdf(src, ["second, another document"])

    seen: list[str] = []

    def summarise(claimed: Claimed, pdf_path: Path, n_pages: int) -> SavedSummary:
        seen.append("called")
        saved = fake_summarise(claimed, pdf_path, n_pages)
        if when == "during the summary":
            swap()
        return saved

    if when == "before the claim":
        swap()
    worker = Worker(folders, db, summarise)
    worker.tick()
    assert seen == ([] if when == "before the claim" else ["called"])
    row = doc_row(db, doc_id)
    assert (row["status"], row["last_error"], row["summary_json"]) == (
        "failed",
        "file_changed: 02791234",
        None,
    )
    worker.summarise = fake_summarise
    worker.tick()  # the scan registers the PDF that is there now
    assert not src.exists()
    (new,) = [r for r in all_rows(db) if r["id"] != doc_id]
    assert sha256_file(Path(new["file_path"])) == new["content_sha256"] != row["content_sha256"]
    assert row["asx_announcement_id"] is None  # given up, so the new PDF can have it
    assert (new["status"], new["asx_announcement_id"]) == ("success", "02791234")


def test_a_pdf_that_breaks_while_it_is_replaced_does_not_keep_the_id(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new content arrives between the hash check and the page count."""
    src = make_text_pdf(folders.input_dir / "BHP_02791234.pdf", ["first"])
    with db.connect() as conn:
        _, doc_id = register_file(conn, src, folders)

    def half_written(path: Path) -> int:
        path.write_bytes(b"half")
        raise PdfUnreadable("corrupt", "half")

    monkeypatch.setattr(worker_module, "page_count", half_written)
    Worker(folders, db, fake_summarise).tick()
    row = doc_row(db, doc_id)
    assert (row["last_error"], row["asx_announcement_id"]) == ("file_changed: 02791234", None)


def test_the_unlocked_copy_of_a_locked_pdf_is_processed(db: Engine, folders: Settings) -> None:
    """What the README says to do: drop in a copy without a password, under the same name."""
    name = f"BHP_{ID}.pdf"
    worker = Worker(folders, db, Scripted())
    locked = make_encrypted_pdf(folders.input_dir / name).read_bytes()
    _settle(worker)
    worker.tick()
    _drop_pdf(folders, name)
    assert worker.tick() + worker.tick() == 1
    failed, good = all_rows(db)
    assert (failed["status"], failed["last_error"]) == ("failed", f"encrypted: {ID}")
    assert Path(failed["file_path"]).read_bytes() == locked  # it stays in failed/
    assert (good["status"], good["asx_announcement_id"]) == ("success", ID)
    refused = _cannot_retry(repo_row(db, failed["id"]), repo_row(db, good["id"]))
    assert refused is not None and "announcement_id_conflict" in refused


def test_a_heartbeat_setting_that_names_a_real_file_deletes_nothing(folders: Settings) -> None:
    folders.heartbeat_file = folders.input_dir / "a.pdf"
    folders.heartbeat_file.write_bytes(b"pdf")
    with capture_logs() as logs:
        worker_module.clear_heartbeat(folders)
    assert folders.heartbeat_file.read_bytes() == b"pdf"
    assert events(logs, "heartbeat_clear_failed")


def test_a_pdf_replaced_outside_input_has_to_be_dropped_there(
    db: Engine, folders: Settings
) -> None:
    """No scan looks into failed/: the reason and ``retry`` must say what to do."""
    src = make_text_pdf(folders.input_dir / "BHP_02791234.pdf", ["first"])
    with db.connect() as conn:
        _, doc_id = register_file(conn, src, folders)
    in_failed = folders.failed_dir / f"{doc_id}_{src.name}"
    src.rename(in_failed)
    make_text_pdf(in_failed, ["another one"])
    with db.begin() as c:
        c.execute(update(documents).values(file_path=str(in_failed)))
    with capture_logs() as logs:
        Worker(folders, db, fake_summarise).tick()
    row = doc_row(db, doc_id)
    assert row["last_error"].startswith("file_changed: 02791234")
    assert "drop the PDF into input/" in row["last_error"]
    assert events(logs, "document_failed")[0]["error"] == row["last_error"]
    with db.connect() as conn:
        problem = _cannot_retry(repo.find_by_id(conn, doc_id))
    assert problem is not None and "input/" in problem and "Rename" not in problem
