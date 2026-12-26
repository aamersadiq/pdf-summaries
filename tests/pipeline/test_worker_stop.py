"""A stop: the document gets STOP_GRACE_SECONDS, then its call is cut and it is given back."""

import json
import random
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import ollama
import pytest
import structlog
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs
from tenacity import wait_fixed
from tests.fixtures.pdfs import make_text_pdf
from tests.llm.slow_server import SlowServer, slow_server
from tests.pipeline.helpers import all_rows, events, names
from tests.tracing.helpers import MODEL, ROOT, SOURCE, Recorder, meta, result, summary
from typer.testing import CliRunner

from pdfsum import cli
from pdfsum.config import Settings
from pdfsum.db import documents as repo
from pdfsum.db.documents import Claimed, LostClaim
from pdfsum.db.schema import llm_calls
from pdfsum.evals.online import Judge
from pdfsum.limits import LOCK_RENEW_SECONDS
from pdfsum.llm import ollama_client
from pdfsum.llm.base import CallStopped, LLMClient, LLMResult, T, TransientLLMError
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.llm.ollama_client import OllamaClient
from pdfsum.pdf.tools import render_pages_png
from pdfsum.pipeline import worker as worker_module
from pdfsum.pipeline.register import register_file
from pdfsum.pipeline.worker import LLMSummariser, SavedSummary, Worker, fake_summarise
from pdfsum.summarise.schema import SectionNotes
from pdfsum.tracing.tracer import NoopTracer, Tracer

pytestmark = pytest.mark.integration

GRACE = 0.3
REPLY: dict[str, object] = {
    "model": "m",
    "created_at": "2026-12-26T00:00:00Z",
    "message": {"role": "assistant", "content": json.dumps(summary().model_dump())},
    "done": True,
    "prompt_eval_count": 50,
    "eval_count": 7,
}


@pytest.fixture
def real(folders: Settings) -> Settings:
    folders.prompts_dir = ROOT / "prompts"
    folders.poll_interval_seconds = 0
    folders.stop_grace_seconds = GRACE
    return folders


@pytest.fixture
def silent() -> Iterator[SlowServer]:
    """A model that never answers."""
    with slow_server(REPLY, mode="hold", trickle_seconds=20) as server:
        yield server


def _client(settings: Settings, server: SlowServer) -> OllamaClient:
    return OllamaClient(settings.model_copy(update={"ollama_base_url": server.url}))


def _worker(
    settings: Settings, db: Engine, client: LLMClient, tracer: Tracer | None = None, **kw: Any
) -> Worker:
    return Worker(settings, db, LLMSummariser(settings, client, MODEL, {}), tracer, **kw)


def _drop(settings: Settings, pages: int = 1, asx_id: str = "02791234") -> Path:
    return make_text_pdf(settings.input_dir / f"BHP_{asx_id}.pdf", [SOURCE] * pages)


@contextmanager
def _running(worker: Worker) -> Iterator[threading.Event]:
    """The loop in a thread. It must have ended within 5 s of the end of the block."""
    stop = threading.Event()
    thread = threading.Thread(target=worker.run_forever, args=(stop,))
    thread.start()
    try:
        yield stop
    finally:
        stop.set()
        thread.join(5)
        assert not thread.is_alive()


def _wait_for(happened: Callable[[], bool]) -> None:
    ends = time.monotonic() + 5
    while not happened():
        assert time.monotonic() < ends, "it did not happen"
        time.sleep(0.01)


def _calls(db: Engine) -> list[Any]:
    with db.connect() as c:
        return list(c.execute(select(llm_calls).order_by(llm_calls.c.section_index)))


def _one(db: Engine) -> Any:
    (row,) = all_rows(db)
    return row


def _assert_given_back(db: Engine, pdf: Path, attempts: int = 0, error: str | None = None) -> None:
    row = _one(db)
    assert (row["status"], row["locked_until"]) == ("pending", None)
    assert (row["attempts"], row["last_error"]) == (attempts, error)
    assert row["summary_json"] is None and row["is_published"] is False
    assert row["file_path"] == str(pdf) and pdf.exists()


def test_stop_event_releases_lock(db: Engine, real: Settings, silent: SlowServer) -> None:
    pdf = _drop(real)
    recorder = Recorder()
    with (
        capture_logs() as logs,
        _running(_worker(real, db, _client(real, silent), recorder.tracer)) as stop,
    ):
        _wait_for(lambda: silent.requests == 1)
        stopped = time.monotonic()
        stop.set()
        assert silent.client_closed.wait(5)
        assert time.monotonic() - stopped > GRACE - 0.1
    _assert_given_back(db, pdf)
    (call,) = _calls(db)
    assert call.outcome == "CallStopped" and "had to stop" in call.error
    assert silent.requests == 1
    assert meta(recorder.one("summarise-document"), "outcome") == "stopped"
    assert events(logs, "document_given_back") and not events(logs, "tick_failed")

    # At once, by another worker, as if nothing had happened.
    other = _worker(real, db, FakeLLMClient([result()]))
    with db.begin() as c:
        claimed = repo.claim_next(c, 900, 3)
    assert claimed is not None and claimed.attempts == 1
    other._process(claimed)
    assert _one(db)["status"] == "success" and not pdf.exists()


def test_a_document_that_ends_in_time_is_saved(db: Engine, real: Settings) -> None:
    real.stop_grace_seconds = 30
    _drop(real)
    with slow_server(REPLY, mode="trickle", trickle_seconds=0.6, interval=0.1) as server:
        with _running(_worker(real, db, _client(real, server))) as stop:
            _wait_for(lambda: server.requests == 1)
            stop.set()
    row = _one(db)
    assert row["status"] == "success" and names(real.processed_dir) == [Path(row["file_path"]).name]
    assert [c.outcome for c in _calls(db)] == ["ok"]


def test_a_stop_on_the_last_attempt_does_not_fail_the_document(
    db: Engine, real: Settings, silent: SlowServer
) -> None:
    pdf = _drop(real)
    worker = _worker(real, db, _client(real, silent))
    worker._discover()
    worker._discover()
    with db.begin() as c:
        c.execute(text("update documents set attempts = 2, last_error = 'llm_transient: x'"))
    with _running(worker) as stop:
        _wait_for(lambda: silent.requests == 1)
        stop.set()
    _assert_given_back(db, pdf, attempts=2, error="llm_transient: x")


class FirstThenSilent(FakeLLMClient):
    """The scripted answers first; after that the model never answers."""

    def __init__(self, script: list[Any], silent: LLMClient, max_concurrency: int = 1) -> None:
        super().__init__(script, max_pages=1, max_concurrency=max_concurrency)
        self._silent = silent
        self._guard = threading.Lock()

    def generate(self, **kw: Any) -> LLMResult[T]:
        with self._guard:
            if self._script:
                return super().generate(**kw)
        return self._silent.generate(**kw)


@pytest.mark.parametrize("at_once", [1, 3])
def test_the_calls_of_finished_sections_are_kept(
    db: Engine,
    real: Settings,
    silent: SlowServer,
    monkeypatch: pytest.MonkeyPatch,
    at_once: int,
) -> None:
    """Four pages, one a section: one is answered, the rest is cut or never starts."""
    threads: list[str] = []
    give_back = repo.give_back

    def spy(*a: Any, **kw: Any) -> None:
        threads.extend(t.name for t in threading.enumerate())
        give_back(*a, **kw)

    monkeypatch.setattr(repo, "give_back", spy)
    real.stop_grace_seconds = 2  # time for every section to reach the model, on a busy machine too
    pdf = _drop(real, pages=4)
    notes = SectionNotes(first_page=1, last_page=1, facts=[])
    client = FirstThenSilent([notes], _client(real, silent), at_once)
    with _running(_worker(real, db, client)) as stop:
        _wait_for(lambda: silent.requests == 1)
        stop.set()
    _assert_given_back(db, pdf)
    # The section that never started has no row: no call was made.
    assert sorted(c.outcome for c in _calls(db)) == ["CallStopped"] * at_once + ["ok"]
    # Nothing of this worker can still write for the document: every section has ended.
    assert threads and not [name for name in threads if "ThreadPoolExecutor" in name]


def test_a_stop_during_a_retry_wait(db: Engine, real: Settings) -> None:
    pdf = _drop(real)
    tried = threading.Event()

    def busy(_request: httpx.Request) -> httpx.Response:
        tried.set()
        return httpx.Response(500, json={"error": "busy"})

    client = OllamaClient(real, client=ollama.Client(transport=httpx.MockTransport(busy)))
    client._wait = wait_fixed(60)
    with _running(_worker(real, db, client)) as stop:
        assert tried.wait(5)
        stop.set()
    _assert_given_back(db, pdf)
    (call,) = _calls(db)
    assert call.outcome == "CallStopped"
    assert "tries made: 1, the last error: busy" in call.error


def test_a_call_that_never_reached_the_model_has_no_row(
    db: Engine, real: Settings, silent: SlowServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time is up while the pages are drawn, before the first request."""
    pdf = _drop(real)
    worker = _worker(real, db, _client(real, silent))
    render = render_pages_png

    def cut_meanwhile(*a: Any) -> list[bytes]:
        worker.stop.set()
        worker._cutoff.cut()
        return render(*a)

    monkeypatch.setattr(ollama_client, "render_pages_png", cut_meanwhile)
    with _running(worker):
        _wait_for(worker.stop.is_set)
    _assert_given_back(db, pdf)
    assert _calls(db) == [] and silent.requests == 0


def test_a_failed_section_does_not_count_when_the_others_were_cut(
    db: Engine, real: Settings, silent: SlowServer
) -> None:
    """Two sections at once: one fails while the other is under way. The third never starts."""

    class FailsMeanwhile(FirstThenSilent):
        def generate(self, **kw: Any) -> LLMResult[T]:
            if kw["pdf"].first_page == 1:
                _wait_for(lambda: silent.requests == 1)
                raise TransientLLMError("http 500")
            return super().generate(**kw)

    pdf = _drop(real, pages=3)
    client = FailsMeanwhile([], _client(real, silent), 2)
    with _running(_worker(real, db, client)) as stop:
        _wait_for(lambda: silent.requests == 1)
        stop.set()
    _assert_given_back(db, pdf)
    assert [c.outcome for c in _calls(db)] == ["TransientLLMError", "CallStopped"]


def test_nothing_is_written_after_the_give_back(
    db: Engine, real: Settings, silent: SlowServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The attempt number is used again, so the fence alone would let an old write through."""
    _drop(real)
    worker = _worker(real, db, _client(real, silent))
    mine: list[Callable[[], None]] = []
    progress_for = worker.progress_for

    def spy(claimed: Claimed) -> Callable[[], None]:
        mine.append(progress_for(claimed))
        return mine[0]

    monkeypatch.setattr(worker, "progress_for", spy)
    after: list[Any] = []
    give_back = repo.give_back

    def then_another_worker_claims(*a: Any, **kw: Any) -> None:
        give_back(*a, **kw)
        a[0].commit()
        with db.begin() as c:
            assert repo.claim_next(c, 900, 3) is not None
        after.append(dict(_one(db)))

    monkeypatch.setattr(repo, "give_back", then_another_worker_claims)
    with _running(worker) as stop:
        _wait_for(lambda: silent.requests == 1)
        stop.set()
    assert after[0]["attempts"] == 1 and after[0]["status"] == "processing"
    with pytest.raises(CallStopped):
        mine[0]()  # a late thread would have to come through here before any call
    assert dict(_one(db)) == after[0]


def test_only_the_owner_can_give_a_document_back(db: Engine, real: Settings) -> None:
    _drop(real)
    worker = _worker(real, db, FakeLLMClient([]))
    worker._discover()
    worker._discover()
    with db.begin() as c:
        claimed = repo.claim_next(c, 900, 3)
    assert claimed is not None
    before = dict(_one(db))
    with db.connect() as c, pytest.raises(LostClaim):
        repo.give_back(c, claimed.id, claimed_attempts=claimed.attempts + 1)
    assert dict(_one(db)) == before
    with db.begin() as c:
        repo.give_back(c, claimed.id, claimed_attempts=claimed.attempts)
    with db.connect() as c, pytest.raises(LostClaim):  # not twice
        repo.give_back(c, claimed.id, claimed_attempts=claimed.attempts)
    assert _one(db)["attempts"] == 0


def test_a_failed_lock_renewal_is_not_tried_again_at_once(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sections that wait for the guard must not each wait for a frozen database."""
    now = [1000.0]
    worker = _worker(real, db, FakeLLMClient([]), clock=lambda: now[0])
    tries: list[float] = []

    def frozen(*_a: Any) -> bool:
        tries.append(now[0])
        now[0] += 12  # the time it took to give up
        raise OperationalError("update", {}, Exception("no answer"))

    monkeypatch.setattr(repo, "renew_lock", frozen)
    progress = worker.progress_for(Claimed(uuid4(), Path("x.pdf"), "1", 1, None))
    for _ in range(4):
        progress()
    assert tries == [1000.0]
    now[0] += LOCK_RENEW_SECONDS
    progress()
    assert len(tries) == 2


def test_a_section_that_waited_for_the_guard_sees_the_cut(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(real, db, FakeLLMClient([]))
    monkeypatch.setattr(worker_module, "LOCK_RENEW_SECONDS", 0)
    tries: list[int] = []
    waiting = threading.Event()

    def cut_meanwhile(*_a: Any) -> bool:
        tries.append(1)
        waiting.wait(1)
        time.sleep(0.1)  # the others are at the guard now
        worker._cutoff.cut()
        return True

    monkeypatch.setattr(repo, "renew_lock", cut_meanwhile)
    progress = worker.progress_for(Claimed(uuid4(), Path("x.pdf"), "1", 1, None))
    ended: list[str] = []

    def section(n: int) -> None:
        if n == 2:
            waiting.set()
        try:
            progress()
            ended.append("went on")
        except CallStopped:
            ended.append("stopped")

    threads = [threading.Thread(target=section, args=(n,)) for n in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert tries == [1]
    assert sorted(ended) == ["stopped", "stopped", "went on"]  # its call is refused later


# --- a stop after the model has answered ---


@pytest.mark.parametrize("step", ["checks", "save", "move"])
def test_a_stop_after_the_answer_still_saves_and_files(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The time runs out in each later step. The summary is paid for, so it is finished."""
    pdf = _drop(real)
    worker = _worker(real, db, FakeLLMClient([result()]))
    owner, name = {
        "checks": (worker_module, "run_checks"),
        "save": (repo, "save_success"),
        "move": (worker_module, "complete_move"),
    }[step]
    function = getattr(owner, name)

    def stop_first(*a: Any, **kw: Any) -> Any:
        worker.stop.set()
        _wait_for(lambda: worker._cutoff.is_cut)
        return function(*a, **kw)

    monkeypatch.setattr(owner, name, stop_first)
    with _running(worker):
        _wait_for(lambda: worker.stop.is_set())
    row = _one(db)
    assert (row["status"], row["attempts"], row["is_published"]) == ("success", 1, True)
    assert names(real.processed_dir) == [Path(row["file_path"]).name] and not pdf.exists()
    assert [c.outcome for c in _calls(db)] == ["ok"]


def test_a_database_that_fails_at_the_give_back_leaves_the_lock(
    db: Engine, real: Settings, silent: SlowServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(*_a: Any, **_kw: Any) -> None:
        raise OperationalError("update", {}, Exception("gone"))

    monkeypatch.setattr(repo, "give_back", gone)
    pdf = _drop(real)
    with capture_logs() as logs, _running(_worker(real, db, _client(real, silent))) as stop:
        _wait_for(lambda: silent.requests == 1)
        stop.set()
    row = _one(db)
    assert (row["status"], row["attempts"]) == ("processing", 1)
    assert row["locked_until"] is not None and pdf.exists()
    assert [c.outcome for c in _calls(db)] == ["CallStopped"]
    assert events(logs, "document_left_locked") and events(logs, "worker_stopped")


def test_the_cut_comes_before_its_log_line(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A log line can block (a full pipe) or fail; the cut must not wait for it."""
    worker = _worker(real, db, FakeLLMClient([]))
    cut_when_logged: list[bool] = []

    class Log:
        def warning(self, event: str, **_kw: Any) -> None:
            assert event == "stop_grace_over"
            cut_when_logged.append(worker._cutoff.is_cut)

    monkeypatch.setattr(worker_module, "log", Log())
    stop = threading.Event()
    with worker._stop_in_time(stop):
        stop.set()
        _wait_for(lambda: bool(cut_when_logged))
    assert cut_when_logged == [True]


def test_a_signal_sets_the_stop_before_its_log_line(monkeypatch: pytest.MonkeyPatch) -> None:
    set_when_logged: list[bool] = []
    with cli._stop_on_signal() as stop:

        class Log:
            def info(self, _event: str, **_kw: Any) -> None:
                set_when_logged.append(stop.is_set())

        monkeypatch.setattr(structlog, "get_logger", Log)
        signal.raise_signal(signal.SIGTERM)
    assert set_when_logged == [True]


def test_a_judge_call_is_cut_and_its_attempt_given_back(
    db: Engine, real: Settings, silent: SlowServer
) -> None:
    real.judge_sample_rate = 1
    _drop(real)
    judge = Judge(_client(real, silent), "judge", {}, random.Random(1))
    recorder = Recorder()
    worker = _worker(real, db, FakeLLMClient([result()]), recorder.tracer, judge=judge)
    worker.tick()
    assert worker.tick() == 1
    with db.begin() as c:
        c.execute(text("update documents set judge_after = now()"))
    with _running(worker) as stop:
        _wait_for(lambda: silent.requests == 1)
        stop.set()
    row = _one(db)
    assert (row["status"], row["judge_attempts"], row["is_published"]) == ("success", 0, True)
    with db.connect() as c:
        assert c.execute(text("select judge_after <= now() from documents")).scalar_one()
    assert [c.outcome for c in _calls(db) if c.kind == "judge"] == ["CallStopped"]
    assert meta(recorder.one("judge-summary"), "outcome") == "stopped"


def test_a_stop_registers_no_more_files(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(real, db, fake_summarise)
    for n in range(3):
        _drop(real, asx_id=f"0279123{n}")
    register = register_file

    def stop_then_register(*a: Any) -> Any:
        worker.stop.set()
        return register(*a)

    monkeypatch.setattr(worker_module, "register_file", stop_then_register)
    worker.tick()
    assert worker.tick() == 0
    assert len(all_rows(db)) == 1 and len(names(real.input_dir)) == 3


# --- pdfsum process ---


@pytest.fixture
def process(
    pg_url: str, db: Engine, real: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[LLMClient, int], Any]]:
    """`pdfsum process`, with a signal that arrives right before the model is called."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", pg_url)
    for name in ("input_dir", "processed_dir", "failed_dir", "stop_grace_seconds", "prompts_dir"):
        monkeypatch.setenv(name.upper(), str(getattr(real, name)))
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    before = [signal.signal(s, lambda *_: None) for s in (signal.SIGINT, signal.SIGTERM)]

    def run(client: LLMClient, signum: int) -> Any:
        real_summariser = LLMSummariser(real, client, MODEL, {})
        summarise = real_summariser.run

        def signalled(*a: Any, **kw: Any) -> SavedSummary:
            signal.raise_signal(signum)
            return summarise(*a, **kw)

        monkeypatch.setattr(real_summariser, "run", signalled)
        monkeypatch.setattr(cli, "make_summarise", lambda _s: real_summariser)
        pdf = _drop(real, pages=2)
        handler = signal.getsignal(signum)
        out = CliRunner().invoke(cli.app, ["process", str(pdf)])
        assert signal.getsignal(signum) is handler  # put back
        return out

    yield run
    signal.signal(signal.SIGINT, before[0])
    signal.signal(signal.SIGTERM, before[1])


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_process_gives_the_document_back(
    db: Engine, real: Settings, silent: SlowServer, process: Any, signum: int
) -> None:
    notes = SectionNotes(first_page=1, last_page=1, facts=[])
    out = process(FirstThenSilent([notes], _client(real, silent)), signum)
    assert out.exit_code == 1, out.output
    assert "pending again" in out.output and "Traceback" not in out.output
    _assert_given_back(db, real.input_dir / "BHP_02791234.pdf")
    assert [c.outcome for c in _calls(db)] == ["ok", "CallStopped"]


def test_process_finishes_a_document_that_ends_in_time(
    db: Engine, real: Settings, process: Any
) -> None:
    out = process(FakeLLMClient([result()]), signal.SIGTERM)
    assert out.exit_code == 0, out.output
    assert _one(db)["status"] == "success"


def test_the_tracer_is_shut_down_after_a_cut(
    db: Engine, real: Settings, silent: SlowServer, process: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    status_then: list[str] = []

    class Closing(NoopTracer):
        def shutdown(self) -> None:
            status_then.append(_one(db)["status"])

    monkeypatch.setattr("pdfsum.tracing.langfuse_tracer.make_tracer", lambda _s: Closing())
    process(FirstThenSilent([], _client(real, silent)), signal.SIGTERM)
    assert status_then == ["pending"]
