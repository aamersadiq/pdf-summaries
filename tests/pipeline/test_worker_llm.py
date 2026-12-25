"""The worker with the real summariser (a scripted client): llm_calls, lock renewal, health."""

import os
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import BaseModel
from sqlalchemy import Engine, select, text
from tests.fixtures.pdfs import make_text_pdf
from tests.pipeline.helpers import all_rows, doc_row, names

from pdfsum.config import Settings
from pdfsum.db import documents as repo
from pdfsum.db.documents import Claimed
from pdfsum.db.schema import eval_results, llm_calls
from pdfsum.llm.base import (
    CallKind,
    CallMeta,
    LLMResult,
    PdfInput,
    PermanentLLMError,
    SchemaError,
    T,
    TransientLLMError,
    Usage,
)
from pdfsum.llm.costs import load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pdf import tools as pdf_tools
from pdfsum.pipeline import worker as worker_module
from pdfsum.pipeline.register import register_file
from pdfsum.pipeline.worker import LLMSummariser, ProviderNotReady, Worker, make_summarise
from pdfsum.summarise.schema import Fact, SectionNotes, Summary

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
ID = "02791234"
MODEL = "claude-sonnet-5-5"
SOURCE = "Revenue was $5m. Profit was $1m. No dividend."


@pytest.fixture
def real(folders: Settings) -> Settings:
    folders.prompts_dir = ROOT / "prompts"
    return folders


def _summary(points: list[str] | None = None) -> Summary:
    return Summary(
        headline="ABC half-year result",
        announcement_type="results",
        key_points=points or ["Revenue was $5m.", "Profit was $1m.", "No dividend."],
        key_figures=[],
        sections=[],
        is_scanned_or_unreadable=False,
    )


def _result(
    usage: Usage | None = None, provider: str = "anthropic", points: list[str] | None = None
) -> LLMResult[Summary]:
    return LLMResult(
        parsed=_summary(points),
        raw="{}",
        usage=usage or Usage(1000, 200, 0),
        latency_ms=900,
        model=MODEL,
        provider=provider,
        request_id="req_1",
    )


def _worker(
    settings: Settings, engine: Engine, client: FakeLLMClient, **kw: Any
) -> tuple[Worker, LLMSummariser]:
    summariser = LLMSummariser(
        settings, client, MODEL, load_prices(ROOT / "config" / "prices.yaml")
    )
    return Worker(settings, engine, summariser, **kw), summariser


def _drop(settings: Settings, pages: int = 2) -> Path:
    return make_text_pdf(
        settings.input_dir / f"BHP_{ID}.pdf", [f"page {i}. {SOURCE}" for i in range(pages)]
    )


def _run_once(worker: Worker) -> None:
    worker.tick()  # the first scan only notes the file
    assert worker.tick() == 1


def _calls(engine: Engine, doc_id: UUID) -> list[Any]:
    with engine.connect() as c:
        return list(
            c.execute(
                select(llm_calls)
                .where(llm_calls.c.document_id == doc_id)
                .order_by(llm_calls.c.created_at)
            )
        )


def test_worker_end_to_end_with_fake_llm_saves_markdown(db: Engine, real: Settings) -> None:
    pdf = _drop(real, pages=3)
    client = FakeLLMClient([_result()])
    worker, _ = _worker(real, db, client)

    _run_once(worker)

    (row,) = all_rows(db)
    assert row["status"] == "success"
    assert row["summary_markdown"].startswith("**ABC half-year result**")
    assert row["summary_json"]["headline"] == "ABC half-year result"
    assert row["announcement_type"] == "results"
    assert (row["model"], row["prompt_version"]) == (MODEL, "v1")
    assert (row["review_state"], row["review_reasons"]) == ("not_needed", [])
    assert row["is_published"] is True
    assert row["page_count"] == 3
    assert not pdf.exists() and names(real.processed_dir) == [f"{row['id']}_{pdf.name}"]
    assert [c.kind for c in client.calls] == ["single"]
    # 1000 in * $2 + 200 out * $10 per million = $0.004
    assert (row["total_input_tokens"], row["total_output_tokens"]) == (1000, 200)
    assert row["total_cost_usd"] == Decimal("0.0040")
    (call,) = _calls(db, row["id"])
    assert (call.kind, call.outcome, call.model, call.prompt_version) == (
        "single",
        "ok",
        MODEL,
        "v1",
    )
    assert call.cost_usd == Decimal("0.004000")


def test_failed_call_recorded_with_error(db: Engine, real: Settings) -> None:
    """A document whose summariser fails still has its llm_calls rows (R35)."""
    _drop(real)
    client = FakeLLMClient([TransientLLMError("the request timed out")])
    worker, _ = _worker(real, db, client)

    _run_once(worker)

    (row,) = all_rows(db)
    assert row["status"] == "pending"  # will be retried
    assert "the request timed out" in row["last_error"]
    (call,) = _calls(db, row["id"])
    assert call.error == "the request timed out"
    assert call.outcome == "TransientLLMError"
    assert (call.model, call.cost_usd, call.input_tokens) == (MODEL, Decimal("0"), 0)


def test_schema_failed_calls_are_recorded_with_their_cost(db: Engine, real: Settings) -> None:
    """A rejected answer was still paid for: tokens, cost and time are written."""
    _drop(real)
    call = CallMeta(Usage(1000, 200, 0), MODEL, "anthropic", 900, "req_bad")
    script: list[BaseModel | LLMResult[Any] | Exception] = [
        SchemaError("{", "cut off", call=call),
        SchemaError("{", "cut off", call=call),
    ]
    worker, _ = _worker(real, db, FakeLLMClient(script))

    _run_once(worker)

    (row,) = all_rows(db)
    assert row["status"] == "pending"
    calls = _calls(db, row["id"])
    assert [(c.outcome, c.error) for c in calls] == [("SchemaError", "cut off")] * 2
    for c in calls:
        assert (c.input_tokens, c.output_tokens, c.latency_ms) == (1000, 200, 900)
        assert (c.cost_usd, c.provider_request_id) == (Decimal("0.004000"), "req_bad")
    assert (row["total_input_tokens"], row["total_output_tokens"]) == (2000, 400)
    assert row["total_cost_usd"] == Decimal("0.0080")


def test_calls_are_recorded_when_the_document_fails_for_good(db: Engine, real: Settings) -> None:
    _drop(real)
    client = FakeLLMClient([PermanentLLMError("refusal")])
    worker, _ = _worker(real, db, client)

    _run_once(worker)

    (row,) = all_rows(db)
    assert row["status"] == "failed" and row["last_error"] == "llm_permanent: refusal"
    assert [c.error for c in _calls(db, row["id"])] == ["refusal"]


def test_a_retry_adds_calls_and_totals(db: Engine, real: Settings) -> None:
    _drop(real)
    script: list[BaseModel | LLMResult[Any] | Exception] = [
        TransientLLMError("boom"),
        _result(),
    ]
    worker, _ = _worker(real, db, FakeLLMClient(script))
    _run_once(worker)
    assert worker.tick() == 1  # the retry, on the next tick

    (row,) = all_rows(db)
    assert row["status"] == "success" and row["attempts"] == 2
    assert [c.outcome for c in _calls(db, row["id"])] == ["TransientLLMError", "ok"]
    assert row["total_input_tokens"] == 1000


def test_split_document_records_every_section_and_the_combine(db: Engine, real: Settings) -> None:
    _drop(real, pages=3)
    notes = [
        SectionNotes(
            first_page=a, last_page=b, facts=[Fact(text="Profit up", figures=["$1m"], page=a)]
        )
        for a, b in ((1, 1), (2, 2), (3, 3))
    ]
    script: list[BaseModel | LLMResult[Any] | Exception] = [*notes, _result()]
    real.max_concurrency = 1
    worker, _ = _worker(real, db, FakeLLMClient(script, max_pages=1))

    _run_once(worker)

    (row,) = all_rows(db)
    assert row["status"] == "success"
    assert [(c.kind, c.section_index, c.page_range) for c in _calls(db, row["id"])] == [
        ("section", 0, "1-1"),
        ("section", 1, "2-2"),
        ("section", 2, "3-3"),
        ("combine", None, None),
    ]


# --- health and lock renewal (R36, R37) ---


class ProbeClient(FakeLLMClient):
    """Notes the heartbeat's age, and the lock's time left, at the start of every call."""

    def __init__(self, script: Any, settings: Settings, engine: Engine, **kw: Any) -> None:
        super().__init__(script, **kw)
        self.settings = settings
        self.engine = engine
        self.beat_ages: list[float] = []
        self.lock_left: list[float] = []

    def generate(
        self,
        *,
        kind: CallKind,
        prompt: str,
        schema: type[T],
        model: str,
        pdf: PdfInput | None = None,
    ) -> LLMResult[T]:
        path = self.settings.heartbeat_file
        self.beat_ages.append(time.time() - path.stat().st_mtime)
        with self.engine.connect() as c:
            self.lock_left.append(
                c.execute(
                    text("select extract(epoch from locked_until - now()) from documents")
                ).scalar_one()
            )
        old = time.time() - 10_000
        os.utime(path, (old, old))  # so the next call has to beat it again
        return super().generate(kind=kind, prompt=prompt, schema=schema, model=model, pdf=pdf)


def test_heartbeat_beats_at_each_llm_call_and_section_boundary(db: Engine, real: Settings) -> None:
    _drop(real, pages=2)
    real.heartbeat_file.write_text("")
    real.max_concurrency = 1
    notes = [
        SectionNotes(first_page=n, last_page=n, facts=[Fact(text="x", figures=[], page=n)])
        for n in (1, 2)
    ]
    script: list[BaseModel | LLMResult[Any] | Exception] = [*notes, _result()]
    client = ProbeClient(script, real, db, max_pages=1)
    worker, _ = _worker(real, db, client)
    worker.tick()  # settle; beats the heartbeat itself
    old = time.time() - 10_000
    os.utime(real.heartbeat_file, (old, old))

    assert worker.tick() == 1

    assert [c.kind for c in client.calls] == ["section", "section", "combine"]
    assert len(client.beat_ages) == 3
    assert all(age < 30 for age in client.beat_ages), client.beat_ages


def test_a_schema_retry_beats_the_heartbeat_again(db: Engine, real: Settings) -> None:
    _drop(real)
    real.heartbeat_file.write_text("")
    script: list[BaseModel | LLMResult[Any] | Exception] = [SchemaError("x", "bad"), _result()]
    client = ProbeClient(script, real, db)
    worker, _ = _worker(real, db, client)
    worker.tick()
    old = time.time() - 10_000
    os.utime(real.heartbeat_file, (old, old))

    assert worker.tick() == 1
    assert len(client.beat_ages) == 2 and all(age < 30 for age in client.beat_ages)


def _claim(engine: Engine, settings: Settings, ttl: int | None = None) -> Claimed:
    pdf = _drop(settings)
    with engine.connect() as conn:
        register_file(conn, pdf, settings)
    with engine.begin() as conn:
        claimed = repo.claim_next(conn, ttl or settings.lock_ttl_seconds, settings.max_attempts)
    assert claimed is not None
    return claimed


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_progress_renews_the_lock_at_most_every_30_seconds(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    claimed = _claim(db, real, ttl=5)
    clock = Clock()
    worker, _ = _worker(real, db, FakeLLMClient([]), clock=clock)
    beats = []
    monkeypatch.setattr(worker, "_beat", lambda: beats.append(clock.now))
    renewals: list[float] = []
    real_renew = repo.renew_lock

    def counting(*args: Any, **kw: Any) -> bool:
        renewals.append(clock.now)
        return real_renew(*args, **kw)

    monkeypatch.setattr(repo, "renew_lock", counting)
    progress = worker.progress_for(claimed)

    for at in (0, 10, 29, 31, 40, 62):
        clock.now = 1000.0 + at
        progress()

    assert len(beats) == 6  # the heartbeat beats on every call
    assert renewals == [1000.0, 1031.0, 1062.0]
    with db.connect() as c:
        left = c.execute(
            text("select extract(epoch from locked_until - now()) from documents")
        ).scalar_one()
    assert left > real.lock_ttl_seconds - 30  # the 5 s lock became a full TTL lock


def test_progress_from_many_threads_renews_once(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    claimed = _claim(db, real)
    worker, _ = _worker(real, db, FakeLLMClient([]), clock=Clock())
    renewals: list[int] = []
    real_renew = repo.renew_lock

    def counting(*args: Any, **kw: Any) -> bool:
        renewals.append(1)
        time.sleep(0.05)
        return real_renew(*args, **kw)

    monkeypatch.setattr(repo, "renew_lock", counting)
    progress = worker.progress_for(claimed)
    threads = [threading.Thread(target=progress) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(renewals) == 1


def test_a_lost_lock_stops_the_summariser_and_saves_nothing(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = _drop(real)
    client = FakeLLMClient([_result()])
    worker, _ = _worker(real, db, client)
    worker.tick()
    real_page_count = pdf_tools.page_count

    def reclaimed_meanwhile(path: Path) -> int:
        """Another worker takes the row between the claim and the first call."""
        with db.begin() as c:
            c.execute(text("update documents set attempts = attempts + 1"))
        return real_page_count(path)

    monkeypatch.setattr(worker_module, "page_count", reclaimed_meanwhile)

    assert worker.tick() == 1

    (row,) = all_rows(db)
    assert client.calls == []  # stopped before spending anything
    assert (row["status"], row["attempts"]) == ("processing", 2)  # the new owner's row
    assert row["summary_json"] is None
    assert pdf.exists()  # not moved
    assert _calls(db, row["id"]) == []


def test_calls_made_before_the_lock_was_lost_are_still_recorded(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop(real, pages=3)
    real.max_concurrency = 1
    note = SectionNotes(first_page=1, last_page=1, facts=[Fact(text="x", figures=[], page=1)])
    client = FakeLLMClient([note, note, note, _result()], max_pages=1)
    worker, _ = _worker(real, db, client)
    worker.tick()
    real_renew = repo.renew_lock
    seen: list[int] = []

    def lose_second_renewal(*args: Any, **kw: Any) -> bool:
        seen.append(1)
        return real_renew(*args, **kw) if len(seen) == 1 else False

    monkeypatch.setattr(repo, "renew_lock", lose_second_renewal)
    monkeypatch.setattr(worker_module, "LOCK_RENEW_SECONDS", 0)  # renew on every call

    assert worker.tick() == 1

    (row,) = all_rows(db)
    assert row["status"] == "processing"  # not failed, not saved: it is not ours any more
    assert len(client.calls) == 1
    assert len(_calls(db, row["id"])) == 1
    assert doc_row(db, row["id"])["summary_json"] is None


# --- the summary and its calls commit together (R39) ---


def test_a_recording_failure_saves_nothing_and_retries(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = _drop(real)
    worker, _ = _worker(real, db, FakeLLMClient([_result()]))
    worker.tick()

    def broken(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("llm_calls is broken")

    monkeypatch.setattr(worker_module, "record_calls", broken)

    assert worker.tick() == 1

    (row,) = all_rows(db)
    assert row["status"] == "pending"  # retried later, not saved
    assert row["attempts"] == 1
    assert "llm_calls_not_recorded" in row["last_error"]
    assert row["summary_json"] is None and row["is_published"] is False
    assert pdf.exists() and names(real.processed_dir) == []
    assert _calls(db, row["id"]) == []


def test_calls_are_recorded_even_when_the_save_finds_the_claim_lost(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = _drop(real)
    worker, _ = _worker(real, db, FakeLLMClient([_result()]))
    worker.tick()

    def lost(*args: Any, **kw: Any) -> None:
        raise repo.LostClaim("taken")

    monkeypatch.setattr(repo, "save_success", lost)

    assert worker.tick() == 1

    (row,) = all_rows(db)
    assert row["status"] == "processing" and row["summary_json"] is None
    assert pdf.exists()
    (call,) = _calls(db, row["id"])  # the spend is on record
    assert call.outcome == "ok"
    assert (row["total_input_tokens"], row["total_cost_usd"]) == (1000, Decimal("0.0040"))


# --- hold or publish (Task 3.4, R50) ---


def _checks(engine: Engine, doc_id: UUID) -> dict[str, Any]:
    with engine.connect() as c:
        rows = c.execute(select(eval_results).where(eval_results.c.document_id == doc_id))
        return {r.check_name: r for r in rows}


def test_clean_summary_published(db: Engine, real: Settings) -> None:
    _drop(real)
    worker, _ = _worker(real, db, FakeLLMClient([_result()]))

    _run_once(worker)

    (row,) = all_rows(db)
    assert (row["review_state"], row["review_reasons"], row["is_published"]) == (
        "not_needed",
        [],
        True,
    )
    checks = _checks(db, row["id"])
    assert sorted(checks) == ["format", "numbers", "tone"]
    assert all(c.passed is True and c.details["status"] == "pass" for c in checks.values())
    assert all(c.eval_run_id is None and c.test_case_id is None for c in checks.values())


def test_failed_check_holds_summary_unpublished(db: Engine, real: Settings) -> None:
    _drop(real)
    bad = ["Revenue was $99m.", "Profit was $1m.", "No dividend."]
    worker, _ = _worker(real, db, FakeLLMClient([_result(points=bad)]))

    _run_once(worker)

    (row,) = all_rows(db)
    assert row["status"] == "success"
    assert (row["review_state"], row["needs_review"], row["is_published"]) == (
        "pending_review",
        True,
        False,
    )
    (reason,) = row["review_reasons"]
    assert reason["check"] == "numbers" and "$99m" in str(reason["detail"])
    checks = _checks(db, row["id"])
    assert checks["numbers"].passed is False and checks["numbers"].details["status"] == "fail"
    assert checks["format"].passed is True


def test_check_that_raises_holds_the_summary(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop(real)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("check bug")

    monkeypatch.setattr(worker_module, "run_checks", boom)
    worker, _ = _worker(real, db, FakeLLMClient([_result()]))

    _run_once(worker)

    (row,) = all_rows(db)
    assert row["status"] == "success" and row["is_published"] is False
    assert row["review_state"] == "pending_review"
    assert row["review_reasons"] == [
        {"check": "checks", "detail": {"error": "RuntimeError: check bug"}}
    ]


def test_check_rows_roll_back_with_the_save(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop(real)

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(worker_module, "save_check_results", boom)
    worker, _ = _worker(real, db, FakeLLMClient([_result()]))

    _run_once(worker)

    (row,) = all_rows(db)
    assert row["status"] == "pending" and row["is_published"] is False
    assert row["summary_json"] is None
    assert _checks(db, row["id"]) == {}


def test_denylist_is_read_once_at_start(real: Settings, tmp_path: Path) -> None:
    deny = tmp_path / "deny.txt"
    deny.write_text("buy\n", encoding="utf-8")
    real.tone_denylist_file = deny
    real.llm_provider = "ollama"
    summariser = make_summarise(real)
    assert isinstance(summariser, LLMSummariser) and summariser.denylist == ["buy"]
    deny.write_text("sell\n", encoding="utf-8")
    assert summariser.denylist == ["buy"]


def test_missing_denylist_is_a_startup_error(real: Settings, tmp_path: Path) -> None:
    real.tone_denylist_file = tmp_path / "nope.txt"
    real.llm_provider = "ollama"
    with pytest.raises(ProviderNotReady, match="nope.txt"):
        make_summarise(real)
