"""The worker with a tracer: what each attempt sends, and that a fault never touches a document."""

import json
import logging
import socket
import time
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from langfuse import LangfuseSpan
from pydantic import BaseModel
from sqlalchemy import Engine, select, text
from structlog.testing import capture_logs
from tests.fixtures.pdfs import make_corrupt_pdf, make_text_pdf
from tests.llm.slow_server import slow_server
from tests.pipeline.helpers import all_rows, events, names
from tests.tracing.helpers import (
    MODEL,
    ROOT,
    SOURCE,
    Broken,
    Recorder,
    attr,
    level,
    meta,
    parent_name,
    result,
    tags,
)

from pdfsum.config import Settings
from pdfsum.db import documents as repo
from pdfsum.db.schema import llm_calls
from pdfsum.llm.base import (
    CallMeta,
    LLMResult,
    PermanentLLMError,
    SchemaError,
    TransientLLMError,
    Usage,
)
from pdfsum.llm.costs import load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pdf.tools import page_count, page_texts
from pdfsum.pipeline import worker as worker_module
from pdfsum.pipeline.register import register_file
from pdfsum.pipeline.worker import LLMSummariser, Worker, fake_summarise
from pdfsum.review.service import apply_decision
from pdfsum.summarise.schema import Fact, SectionNotes
from pdfsum.tracing import langfuse_tracer
from pdfsum.tracing.langfuse_tracer import LangfuseTracer, make_tracer
from pdfsum.tracing.tracer import NOOP_HANDLE, NoopTracer, Tracer

pytestmark = pytest.mark.integration

ID = "02791234"
STATUS_MESSAGE = "langfuse.observation.status_message"
Script = list[BaseModel | LLMResult[Any] | Exception]


@pytest.fixture
def real(folders: Settings) -> Settings:
    folders.prompts_dir = ROOT / "prompts"
    return folders


@pytest.fixture
def rec() -> Recorder:
    return Recorder()


def _worker(
    settings: Settings, engine: Engine, script: Script, tracer: Tracer, max_pages: int = 100
) -> Worker:
    summariser = LLMSummariser(
        settings,
        FakeLLMClient(script, max_pages=max_pages),
        MODEL,
        load_prices(ROOT / "config" / "prices.yaml"),
    )
    return Worker(settings, engine, summariser, tracer)


def _drop(settings: Settings, pages: int = 2) -> Path:
    return make_text_pdf(
        settings.input_dir / f"BHP_{ID}.pdf", [f"page {i}. {SOURCE}" for i in range(pages)]
    )


def _run_once(worker: Worker) -> None:
    worker.tick()  # the first scan only notes the file
    assert worker.tick() == 1


def _calls(engine: Engine) -> list[Any]:
    with engine.connect() as c:
        return list(c.execute(select(llm_calls).order_by(llm_calls.c.created_at)))


def test_trace_metadata_and_span_names(db: Engine, real: Settings, rec: Recorder) -> None:
    _drop(real)
    with capture_logs() as logs:
        _run_once(_worker(real, db, [result()], rec.tracer))

    (row,) = all_rows(db)
    spans = rec.spans()
    assert {s.name: parent_name(spans, s) for s in spans} == {
        "summarise-document": None,
        "register": "summarise-document",
        "claim": "summarise-document",
        "summarise": "summarise-document",
        "single": "summarise",
        "checks": "summarise-document",
        "format": "checks",
        "numbers": "checks",
        "tone": "checks",
        "save": "summarise-document",
        "move": "summarise-document",
    }
    root = rec.one("summarise-document")
    target = str(real.processed_dir / f"{row['id']}_BHP_{ID}.pdf")
    expected = {
        "document_id": str(row["id"]),
        "asx_announcement_id": ID,
        "attempt": 1,
        "provider": "fake",
        "model": MODEL,
        "prompt_version": "v1",
        "page_count": 2,
        "content_sha256": row["content_sha256"],
        "announcement_type": "results",
        "outcome": "published",
        "pdf_path": target,
    }
    assert {k: meta(root, k) for k in expected} == expected
    assert tags(root) == ["provider:fake"]

    register, claim = rec.one("register"), rec.one("claim")
    assert meta(register, "asx_announcement_id") == ID
    assert meta(register, "content_sha256") == row["content_sha256"]
    assert meta(register, "registered_at") == row["created_at"].isoformat()
    assert meta(claim, "attempt") == 1 and meta(claim, "locked_until")
    assert meta(rec.one("summarise"), "path") == "single"
    assert meta(rec.one("numbers"), "status") == "pass"
    assert meta(rec.one("save"), "review_state") == "not_needed"
    assert meta(rec.one("move"), "destination") == target

    # Postgres points at the trace and the call at its generation (R56, R58).
    trace_id = f"{root.context.trace_id:032x}"
    assert row["langfuse_trace_id"] == trace_id
    (call,) = _calls(db)
    assert call.langfuse_trace_id == trace_id
    assert call.langfuse_observation_id == f"{rec.one('single').context.span_id:016x}"
    assert events(logs, "document_saved")


def test_log_lines_carry_the_trace_id(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also in the summariser's threads."""
    import structlog

    _drop(real, pages=2)
    seen: list[Any] = []
    original = FakeLLMClient.generate

    def generate(self: FakeLLMClient, **kw: Any) -> Any:
        seen.append(structlog.contextvars.get_contextvars().get("trace_id"))
        return original(self, **kw)

    monkeypatch.setattr(FakeLLMClient, "generate", generate)
    note = SectionNotes(first_page=1, last_page=1, facts=[Fact(text="x", figures=[], page=1)])
    _run_once(_worker(real, db, [note, note, result()], rec.tracer, max_pages=1))
    (row,) = all_rows(db)
    assert seen == [row["langfuse_trace_id"]] * 3
    assert "trace_id" not in structlog.contextvars.get_contextvars()


def test_split_document_nests_every_call_under_summarise(
    db: Engine, real: Settings, rec: Recorder
) -> None:
    _drop(real, pages=3)
    note = SectionNotes(first_page=1, last_page=1, facts=[Fact(text="x", figures=[], page=1)])
    _run_once(_worker(real, db, [note, note, note, result()], rec.tracer, max_pages=1))

    spans = rec.spans()
    expected = [f"section {n} (pages {n}-{n})" for n in (1, 2, 3)] + ["combine"]
    for name in expected:
        assert parent_name(spans, rec.one(name)) == "summarise"
    assert meta(rec.one("summarise"), "path") == "split"
    stored = [c.langfuse_observation_id for c in _calls(db)]
    assert stored == [f"{rec.one(name).context.span_id:016x}" for name in expected]


def test_failed_calls_are_generations_too(db: Engine, real: Settings, rec: Recorder) -> None:
    _drop(real)
    call = CallMeta(Usage(1000, 200, 0), MODEL, "anthropic", 900, "req_bad")
    error = SchemaError("{oops", "not valid", call=call)
    _run_once(_worker(real, db, [error, result()], rec.tracer))
    first, second = sorted(rec.named("single"), key=lambda s: s.start_time or 0)
    assert level(first) == "ERROR" and meta(first, "error_type") == "SchemaError"
    assert json.loads(attr(first, "langfuse.observation.usage_details")) == {
        "input": 1000,
        "output": 200,
        "cache_read_input_tokens": 0,
    }
    assert json.loads(attr(first, "langfuse.observation.cost_details")) == {"total": 0.004}
    assert (meta(first, "try"), meta(second, "try")) == (1, 2)
    assert [c.outcome for c in _calls(db)] == ["SchemaError", "ok"]
    assert tags(rec.one("summarise-document")) == ["provider:fake"]


def test_a_client_crash_ends_its_generation(db: Engine, real: Settings, rec: Recorder) -> None:
    _drop(real)
    _run_once(_worker(real, db, [RuntimeError("bug")], rec.tracer))
    assert level(rec.one("single")) == level(rec.one("summarise")) == "ERROR"
    assert "failed" in tags(rec.one("summarise-document"))
    assert _calls(db) == []  # as before: only the known LLM errors are recorded


def test_retries_get_their_own_trace(db: Engine, real: Settings, rec: Recorder) -> None:
    _drop(real)
    worker = _worker(real, db, [TransientLLMError("timed out"), result()], rec.tracer)
    _run_once(worker)
    assert worker.tick() == 1

    first, second = sorted(rec.named("summarise-document"), key=lambda s: s.start_time or 0)
    assert "failed" in tags(first) and "failed" not in tags(second)
    assert meta(first, "will_retry") is True
    assert (meta(first, "attempt"), meta(second, "attempt")) == (1, 2)
    (row,) = all_rows(db)
    assert row["langfuse_trace_id"] == f"{second.context.trace_id:032x}"
    assert first.context.trace_id != second.context.trace_id


def test_held_summary_is_tagged(db: Engine, real: Settings, rec: Recorder) -> None:
    _drop(real)
    bad = result(["Revenue was $99m.", "Profit was $1m.", "No dividend."])
    _run_once(_worker(real, db, [bad], rec.tracer))
    root = rec.one("summarise-document")
    assert tags(root) == ["provider:fake", "held-for-review"]
    assert meta(rec.one("numbers"), "status") == "fail"
    assert "$99m" in str(meta(rec.one("numbers"), "details"))


def test_crashed_checks_mark_their_span_and_hold(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("check bug")

    monkeypatch.setattr(worker_module, "run_checks", boom)
    _drop(real)
    _run_once(_worker(real, db, [result()], rec.tracer))
    assert level(rec.one("checks")) == "ERROR"
    assert "held-for-review" in tags(rec.one("summarise-document"))


@pytest.mark.parametrize("case", ["too_many_pages", "corrupt", "missing"])
def test_documents_that_fail_before_the_model_are_traced_as_failed(
    db: Engine,
    real: Settings,
    rec: Recorder,
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf = _drop(real, pages=2)
    if case == "too_many_pages":
        real.max_pages = 1
    elif case == "corrupt":
        make_corrupt_pdf(pdf)
    worker = _worker(real, db, [], rec.tracer)
    if case == "missing":

        def gone(_path: Path) -> int:
            raise FileNotFoundError

        monkeypatch.setattr(worker_module, "page_count", gone)
    _run_once(worker)
    (row,) = all_rows(db)
    root = rec.one("summarise-document")
    assert row["status"] == "failed" and "failed" in tags(root)
    assert root.attributes is not None
    assert root.attributes["langfuse.observation.status_message"] == row["last_error"]
    assert meta(root, "pdf_path") == row["file_path"]
    assert rec.named("summarise") == [] and len(rec.named("move")) == 1


@pytest.mark.parametrize("stage", ["summarise", "save"])
def test_a_lost_claim_ends_its_trace_and_keeps_the_new_owners_trace_id(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    _drop(real)
    real_page_count, real_texts = page_count, page_texts

    def taken() -> None:
        with db.begin() as c:
            c.execute(text("update documents set attempts = 2, langfuse_trace_id = 'theirs'"))

    def count(path: Path) -> int:
        if stage == "summarise":
            taken()
        return real_page_count(path)

    def texts(path: Path) -> list[str]:
        taken()
        return real_texts(path)

    monkeypatch.setattr(worker_module, "page_count", count)
    monkeypatch.setattr(worker_module, "page_texts", texts)
    _run_once(_worker(real, db, [result()], rec.tracer))
    root = rec.one("summarise-document")
    assert meta(root, "outcome") == "claim_lost" and level(root) == "WARNING"
    assert "failed" not in tags(root)
    assert all_rows(db)[0]["langfuse_trace_id"] == "theirs"


def test_trace_id_is_only_written_to_our_own_claim(db: Engine, real: Settings) -> None:
    pdf = _drop(real)
    with db.connect() as conn:
        register_file(conn, pdf, real)
    with db.begin() as conn:
        claimed = repo.claim_next(conn, 60, 3)
        assert claimed is not None
        assert repo.set_trace_id(conn, claimed.id, "mine", claimed_attempts=1) is True
        assert repo.set_trace_id(conn, claimed.id, "stale", claimed_attempts=0) is False
    assert all_rows(db)[0]["langfuse_trace_id"] == "mine"


def test_a_failure_to_store_the_trace_id_does_not_stop_the_document(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("database blip")

    monkeypatch.setattr(repo, "set_trace_id", boom)
    _drop(real)
    with capture_logs() as logs:
        _run_once(_worker(real, db, [result()], rec.tracer))
    (row,) = all_rows(db)
    assert row["status"] == "success" and row["langfuse_trace_id"] is None
    assert events(logs, "trace_id_not_stored")


def test_a_crash_outside_the_known_errors_ends_the_trace(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("connection reset")

    monkeypatch.setattr(repo, "save_success", boom)
    _drop(real)
    worker = _worker(real, db, [result()], rec.tracer)
    worker.tick()
    with pytest.raises(RuntimeError, match="connection reset"):
        worker.tick()
    assert "failed" in tags(rec.one("summarise-document"))
    assert level(rec.one("save")) == "ERROR"


def test_a_rerun_without_a_trace_does_not_keep_the_old_trace_id(
    db: Engine, real: Settings, rec: Recorder
) -> None:
    """Else a decision made on the old trace could publish a summary nobody saw."""
    _drop(real)
    bad = result(["Revenue was $99m.", "Profit was $1m.", "No dividend."])
    worker = _worker(real, db, [bad, bad], rec.tracer)
    _run_once(worker)
    (row,) = all_rows(db)
    assert row["review_state"] == "pending_review" and row["langfuse_trace_id"]
    with db.begin() as conn:
        assert apply_decision(conn, row["id"], "rerun", "me", None, None, datetime.now(UTC))

    broken: Any = Broken()
    worker.tracer = LangfuseTracer(broken, review_queue="q")
    assert worker.tick() == 1
    (row,) = all_rows(db)
    assert row["review_state"] == "pending_review"
    assert row["langfuse_trace_id"] is None


def test_junk_ids_from_the_sdk_do_not_stop_a_document(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = LangfuseSpan.start_observation

    def junk(self: LangfuseSpan, **kw: Any) -> Any:
        child = start(self, **kw)
        child.id = "nul \x00 byte"
        child.trace_id = object()
        return child

    monkeypatch.setattr(LangfuseSpan, "start_observation", junk)
    _drop(real)
    with capture_logs() as logs:
        _run_once(_worker(real, db, [result()], rec.tracer))
    (row,) = all_rows(db)
    assert row["status"] == "success" and row["is_published"] is True
    (call,) = _calls(db)
    assert (call.langfuse_trace_id, call.langfuse_observation_id) == (None, None)
    assert "id" in {e["op"] for e in events(logs, "langfuse_unavailable")}


def _attempt_that_fails(
    real: Settings, db: Engine, rec: Recorder, monkeypatch: pytest.MonkeyPatch, before: Any
) -> Worker:
    """A worker whose model call fails; ``before`` runs just ahead of recording that."""
    _drop(real)
    record = repo.record_failed_attempt

    def recording(*a: Any, **k: Any) -> Any:
        before()
        return record(*a, **k)

    monkeypatch.setattr(repo, "record_failed_attempt", recording)
    worker = _worker(real, db, [PermanentLLMError("model refused")], rec.tracer)
    worker.tick()
    return worker


def test_a_claim_lost_while_recording_a_failure_is_not_a_failure(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def taken() -> None:
        with db.begin() as c:
            c.execute(text("update documents set attempts = 2"))

    assert _attempt_that_fails(real, db, rec, monkeypatch, taken).tick() == 1
    root = rec.one("summarise-document")
    assert meta(root, "outcome") == "claim_lost" and level(root) == "WARNING"
    assert "failed" not in tags(root)


def test_a_database_error_while_recording_a_failure_keeps_the_reason(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down() -> None:
        raise RuntimeError("connection reset")

    worker = _attempt_that_fails(real, db, rec, monkeypatch, down)
    with pytest.raises(RuntimeError, match="connection reset"):
        worker.tick()
    root = rec.one("summarise-document")
    assert meta(root, "outcome") == "failed" and "failed" in tags(root)
    assert level(root) == "ERROR"
    assert attr(root, STATUS_MESSAGE) == "llm_permanent: model refused"
    assert "connection reset" in meta(root, "exception")


def test_a_permanent_model_error_is_traced_as_failed(
    db: Engine, real: Settings, rec: Recorder
) -> None:
    _drop(real)
    _run_once(_worker(real, db, [PermanentLLMError("model refused")], rec.tracer))
    root = rec.one("summarise-document")
    assert "failed" in tags(root) and meta(root, "will_retry") is False
    assert attr(root, STATUS_MESSAGE) == "llm_permanent: model refused"
    assert attr(rec.one("single"), STATUS_MESSAGE) == "PermanentLLMError: model refused"
    (row,) = all_rows(db)
    assert meta(rec.one("move"), "destination") == row["file_path"]


def test_a_duplicate_found_at_save_is_traced_as_one(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def texts(path: Path) -> list[str]:  # the same content succeeds during the checks
        with db.begin() as c:
            c.execute(
                text(
                    "insert into documents (original_name, file_path, content_sha256, status)"
                    " select 'o.pdf', 'processed/o.pdf', content_sha256, 'success' from documents"
                )
            )
        return page_texts(path)

    monkeypatch.setattr(worker_module, "page_texts", texts)
    _drop(real)
    _run_once(_worker(real, db, [result()], rec.tracer))
    root = rec.one("summarise-document")
    assert meta(root, "outcome") == "duplicate" and tags(root) == ["provider:fake"]
    assert meta(rec.one("save"), "status") == "duplicate"


def test_calls_that_cannot_be_recorded_fail_the_trace(
    db: Engine, real: Settings, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("disk full")

    monkeypatch.setattr(worker_module, "record_calls", boom)
    _drop(real)
    _run_once(_worker(real, db, [result()], rec.tracer))
    root = rec.one("summarise-document")
    assert "failed" in tags(root) and meta(root, "will_retry") is True
    assert attr(root, STATUS_MESSAGE).startswith("llm_calls_not_recorded")
    assert level(rec.one("save")) == "ERROR"


# --- Langfuse faults ---


def _outcome(engine: Engine, settings: Settings) -> dict[str, Any]:
    (row,) = all_rows(engine)
    keep = ("status", "review_state", "is_published", "summary_json", "attempts", "last_error")
    return {
        **{k: row[k] for k in keep},
        "calls": [(c.kind, c.outcome, c.cost_usd) for c in _calls(engine)],
        "moved": names(settings.processed_dir) == [f"{row['id']}_BHP_{ID}.pdf"],
    }


@pytest.mark.parametrize("held", [False, True])
def test_langfuse_errors_never_raise(db: Engine, real: Settings, held: bool) -> None:
    """Every SDK call raises, and the document ends exactly as with no tracing at all."""

    points = ["Revenue was $99m.", "Profit was $1m.", "No dividend."] if held else None
    outcomes = []
    broken: Any = Broken()
    for tracer in (NoopTracer(), LangfuseTracer(broken, review_queue="q")):
        with db.begin() as c:
            c.execute(text("TRUNCATE documents CASCADE"))
        for old in real.processed_dir.iterdir():
            old.unlink()
        _drop(real)
        with capture_logs() as logs:
            _run_once(_worker(real, db, [result(points)], tracer))
            tracer.flush()
        outcomes.append(_outcome(db, real))
    assert outcomes[0] == outcomes[1]
    assert outcomes[1]["status"] == "success" and outcomes[1]["moved"]
    assert outcomes[1]["is_published"] is not held
    assert events(logs, "langfuse_unavailable")


def _keys(settings: Settings, host: str) -> Settings:
    return settings.model_copy(
        update={
            "langfuse_enabled": True,
            "langfuse_host": host,
            "langfuse_public_key": f"pk-test-{uuid.uuid4().hex}",
            "langfuse_secret_key": Settings(
                _env_file=None, langfuse_secret_key="sk-test"
            ).langfuse_secret_key,
        }
    )


@pytest.mark.parametrize("fault", ["closed port", "accepts and never answers"])
def test_langfuse_down_or_hanging_does_not_slow_or_fail_a_document(
    db: Engine, real: Settings, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(langfuse_tracer, "EXPORT_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(langfuse_tracer, "WAIT_SECONDS", 3.0)
    with socket.create_server(("127.0.0.1", 0)) as free:
        closed = f"http://127.0.0.1:{free.getsockname()[1]}"
    hanging = fault != "closed port"
    server = slow_server({}, mode="hold", trickle_seconds=60) if hanging else nullcontext()
    with server as running, capture_logs() as logs:
        tracer = make_tracer(_keys(real, running.url if running else closed))
        assert isinstance(tracer, LangfuseTracer)
        _drop(real)
        worker = _worker(real, db, [result()], tracer)
        worker.tick()
        start = time.monotonic()
        assert worker.tick() == 1
        document_seconds = time.monotonic() - start
        start = time.monotonic()
        tracer.flush()
        tracer.shutdown()
        stop_seconds = time.monotonic() - start

    outcome = _outcome(db, real)
    assert outcome["status"] == "success" and outcome["is_published"] and outcome["moved"]
    assert document_seconds < 1  # less than one export timeout: nothing waited on Langfuse
    assert stop_seconds < 7  # two waits of 3 s at most
    exports = [e for e in events(logs, "langfuse_unavailable") if e["op"] == "export"]
    assert exports and exports[0]["error"]
    assert all_rows(db)[0]["langfuse_trace_id"] in exports[0]["trace_ids"]


def test_stopping_does_not_wait_for_a_hanging_send(
    real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait limit is shorter than the send's own timeout, so only the limit can end it."""
    monkeypatch.setattr(langfuse_tracer, "EXPORT_TIMEOUT_SECONDS", 4)
    monkeypatch.setattr(langfuse_tracer, "WAIT_SECONDS", 0.3)
    with capture_logs() as logs:
        with slow_server({}, mode="hold", trickle_seconds=60) as server:
            tracer = make_tracer(_keys(real, server.url))
            with tracer.document_trace(
                document_id=uuid.uuid4(),
                asx_id=ID,
                attempt=1,
                provider="fake",
                model=MODEL,
                prompt_version="v1",
                sha256="a",
            ) as trace:
                trace.finish("published")
            start = time.monotonic()
            tracer.flush()
            tracer.shutdown()
            stop_seconds = time.monotonic() - start
        # Let the abandoned send end here, so its log line is not caught by another test.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and "export" not in {e.get("op") for e in logs}:
            time.sleep(0.05)
    assert stop_seconds < 2
    assert {"flush", "shutdown", "export"} <= {e.get("op") for e in logs}


def test_sdk_warnings_reach_structlog() -> None:
    langfuse_tracer._route_sdk_logs()
    with capture_logs() as logs:
        logging.getLogger("langfuse").error("score not sent")
    assert [(e["event"], e["op"], e["error"]) for e in logs] == [
        ("langfuse_unavailable", "sdk", "score not sent")
    ]


def test_noop_handle_is_the_worker_default(db: Engine, real: Settings) -> None:
    worker = Worker(real, db, fake_summarise)
    _drop(real)
    _run_once(worker)
    assert all_rows(db)[0]["langfuse_trace_id"] is None and NOOP_HANDLE.trace_id is None
