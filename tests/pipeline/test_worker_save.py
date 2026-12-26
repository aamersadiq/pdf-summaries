"""The database fails while a finished, paid summary is saved: nothing is lost or written twice."""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event, select, text
from sqlalchemy.exc import SQLAlchemyError
from structlog.testing import capture_logs
from tests.db.frozen import FreezableProxy, freezable
from tests.fixtures.pdfs import make_text_pdf
from tests.pipeline.helpers import all_rows, events, names
from tests.tracing.helpers import MODEL, ROOT, SOURCE, result

from pdfsum.config import Settings
from pdfsum.db import documents as repo
from pdfsum.db import engine as engine_module
from pdfsum.db.engine import make_engine
from pdfsum.db.schema import eval_results, llm_calls
from pdfsum.llm.costs import cost_usd, load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pipeline import worker as worker_module
from pdfsum.pipeline.reconcile import complete_move
from pdfsum.pipeline.worker import LLMSummariser, Worker

pytestmark = pytest.mark.integration

PRICES = load_prices(ROOT / "config" / "prices.yaml")
STOPPING = pytest.mark.parametrize("stopping", [False, True], ids=["running", "stopping"])


@pytest.fixture
def real(folders: Settings) -> Settings:
    folders.prompts_dir = ROOT / "prompts"
    return folders


@dataclass
class Setup:
    db: Engine  # not through the proxy: what is really stored
    engine: Engine  # the worker's
    proxy: FreezableProxy
    worker: Worker
    pdf: Path


@pytest.fixture
def setup(
    db: Engine, pg_url: str, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Setup]:
    """A registered document, and a worker whose database gives up on an answer after 0.5 s."""
    monkeypatch.setattr(engine_module, "ANSWER_MARGIN_SECONDS", 0.2)
    monkeypatch.setattr(engine_module, "CONNECT_SECONDS", 2)
    pdf = make_text_pdf(real.input_dir / "BHP_02791234.pdf", [SOURCE])
    with freezable(pg_url) as proxy:
        engine = make_engine(proxy.url, timeout_seconds=0.3)
        worker = Worker(real, engine, LLMSummariser(real, FakeLLMClient([result()]), MODEL, PRICES))
        worker._discover()
        worker._discover()
        assert _one(db)["status"] == "pending"
        yield Setup(db, engine, proxy, worker, pdf)
        engine.dispose()


def _stop_now(worker: Worker) -> None:
    """As when a stop has used up its time."""
    worker.stop.set()
    worker._cutoff.cut()


@contextmanager
def _stalls(db: Engine, times: int, when: str) -> Iterator[None]:
    """The first ``times`` updates of ``documents`` that match ``when`` take 0.6 s."""
    with db.begin() as c:
        c.execute(text("create sequence stall_seq"))  # a sequence survives a rollback
        c.execute(
            text(
                "create function stall() returns trigger language plpgsql as $$ begin "
                f"if {when} then if nextval('stall_seq') <= {times} then "
                "perform pg_sleep(0.6); end if; end if; return new; end $$"
            )
        )
        c.execute(
            text(
                "create trigger stall before update on documents "
                "for each row execute function stall()"
            )
        )
    try:
        yield
    finally:
        with db.begin() as c:
            c.execute(text("drop trigger stall on documents"))
            c.execute(text("drop function stall()"))
            c.execute(text("drop sequence stall_seq"))


SAVE = "new.status = 'success' and old.status = 'processing'"
CALLS = "new.total_input_tokens <> old.total_input_tokens"


@contextmanager
def _at_the_commit(engine: Engine, act: Callable[[int, Any], None]) -> Iterator[list[int]]:
    """Call ``act(n, connection)`` right before the n-th commit that has the saved summary."""
    seen: list[int] = []

    def commit(conn: Any) -> None:
        row = conn.exec_driver_sql("select status from documents").first()
        if row is not None and row.status == "success":
            seen.append(1)
            act(len(seen), conn)

    event.listen(engine, "commit", commit)
    try:
        yield seen
    finally:
        event.remove(engine, "commit", commit)


def _calls(db: Engine) -> list[Any]:
    with db.connect() as c:
        return list(c.execute(select(llm_calls)))


def _one(db: Engine) -> Any:
    (row,) = all_rows(db)
    return row


def _assert_spend_logged(logs: Any) -> None:
    """The model was paid, and the log says how much."""
    (line,) = events(logs, "llm_calls_not_recorded")
    used = result().usage
    assert (line["calls"], line["input_tokens"]) == (1, used.input_tokens)
    assert line["output_tokens"] == used.output_tokens > 0
    assert line["cost_usd"] == str(cost_usd(MODEL, used, PRICES, provider="anthropic"))
    assert Decimal(line["cost_usd"]) > 0


def _assert_saved_once(s: Setup, real: Settings) -> None:
    row = _one(s.db)
    assert (row["status"], row["attempts"], row["locked_until"]) == ("success", 1, None)
    assert row["is_published"] is True and row["last_error"] is None
    assert [c.outcome for c in _calls(s.db)] == ["ok"]
    assert row["total_input_tokens"] == _calls(s.db)[0].input_tokens > 0
    with s.db.connect() as c:
        assert len(c.execute(select(eval_results)).all()) == 3
    assert not s.pdf.exists()
    assert names(real.processed_dir) == [Path(row["file_path"]).name]


@STOPPING
@pytest.mark.parametrize("when", [SAVE, CALLS], ids=["save", "calls"])
def test_a_stall_in_the_save_is_saved_again(
    setup: Setup, real: Settings, when: str, stopping: bool
) -> None:
    if stopping:
        _stop_after_the_model(setup.worker)
    with _stalls(setup.db, 1, when), capture_logs() as logs:
        setup.worker.tick()
    _assert_saved_once(setup, real)
    assert events(logs, "save_interrupted") and not events(logs, "document_given_back")


def _stop_after_the_model(worker: Worker) -> None:
    summarise = worker.summarise
    assert isinstance(summarise, LLMSummariser)
    run = summarise.run

    def then_stop(*a: Any, **kw: Any) -> Any:
        saved = run(*a, **kw)
        _stop_now(worker)
        return saved

    summarise.run = then_stop  # type: ignore[method-assign]


@STOPPING
def test_a_commit_that_was_applied_is_not_written_again(
    setup: Setup, real: Settings, stopping: bool
) -> None:
    """The commit reaches the database, its answer does not reach us."""
    if stopping:
        _stop_after_the_model(setup.worker)

    def applied(n: int, conn: Any) -> None:
        if n == 1:
            conn.exec_driver_sql("commit; begin")
            _freeze_for_a_moment(setup.proxy)

    with _at_the_commit(setup.engine, applied), capture_logs() as logs:
        setup.worker.tick()
    _assert_saved_once(setup, real)
    assert events(logs, "save_was_applied")


def _freeze_for_a_moment(proxy: FreezableProxy) -> None:
    proxy.frozen.set()
    threading.Timer(0.7, proxy.frozen.clear).start()


@STOPPING
def test_a_commit_that_was_not_applied_is_saved_again(
    setup: Setup, real: Settings, stopping: bool
) -> None:
    if stopping:
        _stop_after_the_model(setup.worker)

    def lost(n: int, conn: Any) -> None:
        if n == 1:
            conn.exec_driver_sql("rollback; begin")
            _freeze_for_a_moment(setup.proxy)

    with _at_the_commit(setup.engine, lost), capture_logs() as logs:
        setup.worker.tick()
    _assert_saved_once(setup, real)
    assert events(logs, "save_interrupted") and not events(logs, "save_was_applied")


@STOPPING
def test_two_failed_saves_end_the_attempt_with_its_calls(
    setup: Setup, real: Settings, stopping: bool
) -> None:
    if stopping:
        _stop_after_the_model(setup.worker)
    with _stalls(setup.db, 2, SAVE), capture_logs() as logs:
        setup.worker.tick()
    row = _one(setup.db)
    assert (row["status"], row["locked_until"], row["summary_json"]) == ("pending", None, None)
    assert row["attempts"] == (0 if stopping else 1)
    assert row["last_error"] == (None if stopping else "not_saved: QueryCanceled")
    assert [c.outcome for c in _calls(setup.db)] == ["ok"]
    assert row["total_input_tokens"] > 0
    assert setup.pdf.exists() and names(real.processed_dir) == []
    assert bool(events(logs, "document_given_back")) is stopping


def test_two_failed_saves_on_the_last_attempt_file_the_pdf_as_failed(
    setup: Setup, real: Settings
) -> None:
    with setup.db.begin() as c:
        c.execute(text("update documents set attempts = 2"))
    with _stalls(setup.db, 2, SAVE):
        setup.worker.tick()
    row = _one(setup.db)
    assert (row["status"], row["attempts"]) == ("failed", 3)
    assert [c.outcome for c in _calls(setup.db)] == ["ok"]
    assert not setup.pdf.exists() and len(names(real.failed_dir)) == 1


def test_a_second_commit_that_was_applied_is_seen_too(setup: Setup, real: Settings) -> None:
    def act(n: int, conn: Any) -> None:
        if n <= 2:
            conn.exec_driver_sql("rollback; begin" if n == 1 else "commit; begin")
            _freeze_for_a_moment(setup.proxy)

    with _at_the_commit(setup.engine, act), capture_logs() as logs:
        setup.worker.tick()
    _assert_saved_once(setup, real)
    assert events(logs, "save_failed") and events(logs, "save_was_applied")


@STOPPING
def test_a_database_that_stays_away_leaves_the_lock_to_run_out(
    setup: Setup, stopping: bool
) -> None:
    if stopping:
        _stop_after_the_model(setup.worker)
    began: list[float] = []

    def gone(_n: int, _conn: Any) -> None:
        began.append(time.monotonic())
        setup.proxy.frozen.set()

    with (
        _at_the_commit(setup.engine, gone),
        capture_logs() as logs,
        pytest.raises(SQLAlchemyError),
    ):
        setup.worker.tick()
    # The commit, then one connect for each of the two later writes.
    assert time.monotonic() - began[0] < 0.5 + 2 * 2 + 1.5
    row = _one(setup.db)
    assert (row["status"], row["attempts"]) == ("processing", 1)
    assert row["locked_until"] is not None and _calls(setup.db) == []
    assert setup.pdf.exists()
    (left,) = events(logs, "document_left_locked")
    assert left["document_id"] == str(row["id"])
    _assert_spend_logged(logs)


@pytest.mark.parametrize("change", ["attempts = 2", "status = 'failed'"])
def test_a_claim_that_another_worker_took_keeps_its_calls(
    setup: Setup, real: Settings, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The first save fails; before the second, another worker claims the document, or fails it
    because the lock ran out on its last attempt."""
    save = repo.save_success
    seen: list[int] = []

    def fail_then_lose(conn: Any, *a: Any, **kw: Any) -> None:
        seen.append(1)
        if len(seen) == 1:
            conn.exec_driver_sql("select pg_sleep(0.6)")
        with setup.db.begin() as c:
            c.execute(text(f"update documents set {change}"))
        save(conn, *a, **kw)

    monkeypatch.setattr(repo, "save_success", fail_then_lose)
    with capture_logs() as logs:
        setup.worker.tick()
    row = _one(setup.db)
    assert row["summary_json"] is None and row["status"] in ("processing", "failed")
    assert [c.outcome for c in _calls(setup.db)] == ["ok"]
    assert events(logs, "claim_lost") and names(real.processed_dir) == []


def test_the_judge_draw_is_made_once(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    draws: list[bool] = []

    def draw(_saved: Any) -> bool:
        draws.append(not draws)
        return draws[-1]

    monkeypatch.setattr(setup.worker, "_wants_judge", draw)
    with _stalls(setup.db, 1, SAVE):
        setup.worker.tick()
    assert draws == [True] and _one(setup.db)["judge_after"] is not None


def test_a_refused_call_row_still_ends_the_attempt(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database is there but refuses the calls: the attempt must not stay locked."""

    def refused(conn: Any, *_a: Any) -> Any:
        conn.exec_driver_sql("insert into llm_calls (kind) values (null)")

    monkeypatch.setattr(worker_module, "record_calls", refused)
    with capture_logs() as logs:
        setup.worker.tick()
    row = _one(setup.db)
    assert (row["status"], row["attempts"]) == ("pending", 1)
    assert row["last_error"] == "not_saved: NotNullViolation"
    _assert_spend_logged(logs)


def test_a_pdf_that_another_process_filed_stays_where_it_is(
    setup: Setup, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The save was applied but its answer was lost. Before this worker moves the PDF, another
    process scans, sees an interrupted move and finishes it."""
    other = Worker(real, setup.db, LLMSummariser(real, FakeLLMClient([]), MODEL, {}))
    other._discover()  # the first scan only notes the file

    def applied(n: int, conn: Any) -> None:
        if n == 1:
            conn.exec_driver_sql("commit; begin")
            _freeze_for_a_moment(setup.proxy)

    def second(*args: Any) -> Path | None:
        other._discover()
        assert not setup.pdf.exists()
        return complete_move(*args)

    monkeypatch.setattr(worker_module, "complete_move", second)
    with _at_the_commit(setup.engine, applied), capture_logs() as logs:
        setup.worker.tick()
    assert events(logs, "save_was_applied")
    assert not events(logs, "move_failed") and not events(logs, "move_blocked")
    _assert_saved_once(setup, real)

    other.startup()
    other.tick()
    other.tick()
    _assert_saved_once(setup, real)
    assert names(real.input_dir) == [] and names(real.failed_dir) == []


def test_the_spend_is_logged_once_when_the_calls_and_the_commit_fail(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The calls are refused, and then the database goes away before the attempt is committed."""

    def refused(conn: Any, *_a: Any) -> Any:
        conn.exec_driver_sql("insert into llm_calls (kind) values (null)")

    monkeypatch.setattr(worker_module, "record_calls", refused)

    def gone(conn: Any) -> None:
        row = conn.exec_driver_sql("select last_error from documents").first()
        if row is not None and row.last_error == "not_saved: NotNullViolation":
            raise RuntimeError("the connection is gone")

    event.listen(setup.engine, "commit", gone)
    with capture_logs() as logs, pytest.raises(RuntimeError):
        setup.worker.tick()
    assert events(logs, "document_left_locked")
    _assert_spend_logged(logs)
