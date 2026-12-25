"""What the worker does for review: check scores, the queue, and the sync in its loop."""

import threading
import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text
from structlog.testing import capture_logs
from tests.fixtures.pdfs import make_text_pdf
from tests.pipeline.helpers import all_rows, events
from tests.tracing.helpers import MODEL, ROOT, SOURCE, result

from pdfsum.checks.checks import CheckResult, describe
from pdfsum.config import Settings
from pdfsum.db.evals import save_check_results
from pdfsum.llm.costs import load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pipeline import worker as worker_module
from pdfsum.pipeline.worker import LLMSummariser, Worker, fake_summarise
from pdfsum.tracing.tracer import NoopHandle, NoopTracer, ReviewScore

pytestmark = pytest.mark.integration

TRACE = "a" * 32
BAD = ["Revenue was $99m.", "Profit was $1m.", "No dividend."]


class Spy(NoopTracer):
    enabled = True

    def __init__(self, engine: Engine, fail: bool = False) -> None:
        self.engine = engine
        self.fail = fail
        self.scores: dict[str, tuple[Any, Any]] = {}
        self.items: list[str] = []
        self.reads = 0

    def document_trace(self, **_k: Any) -> Any:
        handle = NoopHandle()
        handle.trace_id = TRACE
        return nullcontext(handle)

    def _after_commit(self) -> None:
        (row,) = all_rows(self.engine)
        assert row["status"] == "success"
        if self.fail:
            raise RuntimeError("langfuse is broken")

    def score(self, *, trace_id: str, name: str, value: Any, **kw: Any) -> None:
        assert trace_id == TRACE
        self._after_commit()
        self.scores[name] = (value, kw["comment"])

    def add_to_review_queue(self, trace_id: str) -> bool:
        self._after_commit()
        self.items.append(trace_id)
        return True

    def queued_traces(self, since: datetime) -> set[str] | None:
        return set(self.items)

    def review_decisions(self, trace_ids: Any) -> list[ReviewScore] | None:
        self.reads += 1
        return []


def _worker(settings: Settings, db: Engine, tracer: Spy, points: list[str] | None) -> Worker:
    settings.prompts_dir = ROOT / "prompts"
    make_text_pdf(settings.input_dir / "BHP_02791234.pdf", [SOURCE])
    prices = load_prices(ROOT / "config" / "prices.yaml")
    client = FakeLLMClient([result(points)])
    return Worker(settings, db, LLMSummariser(settings, client, MODEL, prices), tracer)


def _run_once(worker: Worker) -> None:
    worker.tick()
    assert worker.tick() == 1


def test_held_summary_added_to_queue(db: Engine, folders: Settings) -> None:
    tracer = Spy(db)
    _run_once(_worker(folders, db, tracer, BAD))
    assert tracer.items == [TRACE]
    assert all_rows(db)[0]["review_queued_at"] is not None
    assert tracer.scores["format"] == (True, None) and tracer.scores["tone"] == (True, None)
    value, comment = tracer.scores["numbers"]
    assert value == "fail" and "$99m" in comment


def test_published_summary_is_scored_but_not_queued(db: Engine, folders: Settings) -> None:
    tracer = Spy(db)
    _run_once(_worker(folders, db, tracer, None))
    assert tracer.items == [] and all_rows(db)[0]["is_published"] is True
    assert {k: v[0] for k, v in tracer.scores.items()} == {
        "format": True,
        "numbers": "pass",
        "tone": True,
    }


def test_a_fake_summary_is_queued_without_scores(db: Engine, folders: Settings) -> None:
    tracer = Spy(db)
    worker = _worker(folders, db, tracer, None)
    worker.summarise = fake_summarise
    _run_once(worker)
    assert tracer.items == [TRACE] and tracer.scores == {}


@pytest.mark.parametrize("points", [None, BAD])
def test_a_broken_tracer_changes_no_outcome(
    db: Engine, folders: Settings, points: list[str] | None
) -> None:
    worker = _worker(folders, db, Spy(db, fail=True), points)
    _run_once(worker)
    (row,) = all_rows(db)
    assert row["status"] == "success" and row["is_published"] is (points is None)
    assert Path(row["file_path"]).parent == folders.processed_dir
    assert row["review_queued_at"] is None


def test_a_stopping_worker_leaves_the_queue_to_the_next_start(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Docker allows 10 s: no new call to Langfuse once the signal has arrived."""
    tracer = Spy(db)
    worker = _worker(folders, db, tracer, BAD)
    worker.tick()

    def stop_then_save(*a: Any) -> None:
        worker.stop.set()
        save_check_results(*a)

    monkeypatch.setattr("pdfsum.pipeline.worker.save_check_results", stop_then_save)
    assert worker.tick() == 1
    assert all_rows(db)[0]["review_state"] == "pending_review"
    assert tracer.items == [] and tracer.reads == 0


def test_sync_runs_on_its_own_interval_between_documents(db: Engine, folders: Settings) -> None:
    now = [1000.0]
    tracer = Spy(db)
    worker = _worker(folders, db, tracer, BAD)
    worker._clock = lambda: now[0]
    _run_once(worker)
    assert tracer.reads == 0  # the first tick used this interval, with nothing held yet
    now[0] += folders.review_sync_seconds
    worker.tick()
    worker.tick()
    assert tracer.reads == 1
    now[0] += folders.review_sync_seconds
    worker.tick()
    assert tracer.reads == 2


def test_sync_runs_while_the_loop_is_idle_and_beats(
    db: Engine, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_module, "_BEAT_SECONDS", 0.05)
    folders.poll_interval_seconds = 60  # one tick only: the rest is idle time
    folders.review_sync_seconds = 1
    tracer = Spy(db)
    worker = _worker(folders, db, tracer, BAD)
    _run_once(worker)
    before = tracer.reads
    stop = threading.Event()
    thread = threading.Thread(target=worker.run_forever, args=(stop,))
    thread.start()
    deadline = time.monotonic() + 15
    while tracer.reads < before + 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    stop.set()
    thread.join(10)
    assert tracer.reads >= before + 2 and folders.heartbeat_file.exists()


def test_a_database_fault_in_the_sync_does_not_stop_the_loop(db: Engine, folders: Settings) -> None:
    worker = _worker(folders, db, Spy(db), BAD)
    _run_once(worker)
    worker._clock = lambda: 1e9
    with db.begin() as c:
        c.execute(text("alter table documents rename column review_queued_at to hidden"))
    try:
        with capture_logs() as logs:
            worker._sync_reviews()
    finally:
        with db.begin() as c:
            c.execute(text("alter table documents rename column hidden to review_queued_at"))
    assert events(logs, "review_sync_failed")


def test_check_comments_say_what_was_wrong() -> None:
    missing = {"missing": [{"text": "$9m", "where": "headline"}, {"text": "4%", "where": "x"}]}
    assert describe(CheckResult("numbers", "fail", missing)) == (
        "Not found in the PDF: $9m (headline), 4% (x)"
    )
    assert describe(CheckResult("tone", "fail", {"words": ["buy", "strong"]})) == (
        "Advice or opinion words that the PDF does not use: buy, strong"
    )
    assert describe(CheckResult("format", "fail", {"problems": ["A.", "B."]})) == "A. B."
    assert describe(CheckResult("numbers", "unverifiable", {"missing": []})) == (
        "The PDF has no text to check the numbers against."
    )
    assert describe(CheckResult("tone", "pass", {"words": []})) is None
