"""The model provider is in trouble: no document is lost for it, and the worker waits."""

import random
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from structlog.testing import capture_logs
from tests.fixtures.pdfs import make_text_pdf
from tests.pipeline.helpers import all_rows, events, names
from tests.tracing.helpers import MODEL, ROOT, SOURCE, result

from pdfsum.config import Settings
from pdfsum.db.schema import eval_results, llm_calls
from pdfsum.evals.judge import Faithfulness
from pdfsum.evals.online import Judge
from pdfsum.llm.base import (
    LLMResult,
    LLMTimeoutError,
    ProviderBusy,
    ProviderUnavailable,
    TransientLLMError,
    Usage,
)
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pipeline.worker import LLMSummariser, Worker

pytestmark = pytest.mark.integration

NO_CREDIT = "http_400: Your credit balance is too low"
BUSY = "http_529: overloaded"
MINUTE = 60.0


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def real(folders: Settings) -> Settings:
    folders.prompts_dir = ROOT / "prompts"
    folders.tone_denylist_file = ROOT / "config" / "tone_denylist.txt"
    return folders


def _worker(
    settings: Settings,
    db: Engine,
    clock: Clock,
    script: list[Any],
    judge: FakeLLMClient | None = None,
) -> tuple[Worker, FakeLLMClient]:
    client = FakeLLMClient(script)
    summariser = LLMSummariser(settings, client, MODEL, {})
    judging = Judge(judge, "judge", {}, random.Random(1)) if judge is not None else None
    return Worker(settings, db, summariser, judge=judging, clock=clock), client


def _drop(settings: Settings, asx_id: str) -> Path:
    return make_text_pdf(settings.input_dir / f"BHP_{asx_id}.pdf", [f"{SOURCE} {asx_id}"])


def _calls(db: Engine) -> list[str]:
    with db.connect() as c:
        return list(c.execute(select(llm_calls.c.outcome)).scalars())


def test_a_provider_that_cannot_be_used_costs_no_document_an_attempt(
    db: Engine, real: Settings, clock: Clock
) -> None:
    pdfs = [_drop(real, "02791234"), _drop(real, "02791235")]
    failures = [ProviderUnavailable(NO_CREDIT) for _ in range(5)]
    worker, client = _worker(real, db, clock, [*failures, result(), result()])
    worker.tick()
    for n in range(1, 6):  # more often than MAX_ATTEMPTS
        with capture_logs() as logs:
            assert worker.tick() == 1  # the second document is not even tried
            assert worker.tick() == 0  # the pause
        assert len(client.calls) == n
        (error,) = events(logs, "provider_cannot_be_used")
        assert (error["log_level"], error["error"]) == ("error", NO_CREDIT)
        assert error["pause_seconds"] == 300 and "API key" in error["hint"]
        assert not [e for e in logs if e["log_level"] == "error" and e is not error]
        rows = all_rows(db)
        assert [(r["status"], r["attempts"]) for r in rows] == [("pending", 0)] * 2
        assert sorted(str(r["last_error"]) for r in rows) == [
            "None",
            f"llm_unavailable: {NO_CREDIT}",
        ]
        assert all(pdf.exists() for pdf in pdfs) and names(real.failed_dir) == []
        clock.now += 299
        assert worker.tick() == 0
        clock.now += 1
    assert worker.tick() == 2
    assert [(r["status"], r["last_error"]) for r in all_rows(db)] == [("success", None)] * 2
    assert sorted(_calls(db)) == ["ProviderUnavailable"] * 5 + ["ok"] * 2


def test_the_length_of_the_pause_is_a_setting(db: Engine, real: Settings, clock: Clock) -> None:
    real.provider_pause_seconds = 7
    _drop(real, "02791234")
    worker, client = _worker(real, db, clock, [ProviderUnavailable("http_401: no"), result()])
    worker.tick()
    worker.tick()
    clock.now += 7
    assert worker.tick() == 1 and len(client.calls) == 2


def test_everything_that_needs_no_model_goes_on(db: Engine, real: Settings, clock: Clock) -> None:
    _drop(real, "02791234")
    worker, _ = _worker(real, db, clock, [ProviderUnavailable("http_401: no")])
    synced: list[int] = []
    worker._sync_reviews = lambda: synced.append(1)  # type: ignore[method-assign]
    worker.tick()
    worker.tick()
    real.heartbeat_file.unlink(missing_ok=True)
    worker._beat()
    _drop(real, "02791235")
    make_text_pdf(real.input_dir / "no id.pdf", [SOURCE])
    before = len(synced)
    worker.tick()
    worker.tick()
    assert sorted(str(r["status"]) for r in all_rows(db)) == ["failed", "pending", "pending"]
    assert len(names(real.failed_dir)) == 1  # the one without an ID is filed
    assert len(synced) > before and real.heartbeat_file.exists()


def test_a_busy_provider_makes_the_worker_wait_5_then_30_minutes(
    db: Engine, real: Settings, clock: Clock
) -> None:
    for n in range(4, 7):
        _drop(real, f"0279123{n}")
    worker, client = _worker(
        real, db, clock, [ProviderBusy(BUSY), ProviderBusy(BUSY), result(), result(), result()]
    )
    worker.tick()
    with capture_logs() as logs:
        assert worker.tick() == 1
    (wait,) = events(logs, "provider_busy")
    assert (wait["pause_seconds"], wait["error"]) == (300, BUSY)
    row = all_rows(db)[0]
    assert (row["status"], row["attempts"], row["last_error"]) == (
        "pending",
        1,
        f"llm_busy: {BUSY}",
    )
    clock.now += 5 * MINUTE - 1
    assert worker.tick() == 0
    clock.now += 1
    assert worker.tick() == 1  # the second time
    clock.now += 30 * MINUTE - 1
    assert worker.tick() == 0
    clock.now += 1
    assert worker.tick() == 3  # it answers: no pause between the documents
    assert len(client.calls) == 5
    assert {str(r["status"]) for r in all_rows(db)} == {"success"}


def test_after_an_answer_the_next_pause_is_short_again(
    db: Engine, real: Settings, clock: Clock
) -> None:
    _drop(real, "02791234")
    worker, _ = _worker(real, db, clock, [ProviderBusy(BUSY), result(), ProviderBusy(BUSY)])
    worker.tick()
    worker.tick()
    clock.now += 5 * MINUTE
    assert worker.tick() == 1
    _drop(real, "02791235")
    worker.tick()
    with capture_logs() as logs:
        assert worker.tick() == 1
    assert events(logs, "provider_busy")[0]["pause_seconds"] == 300


@pytest.mark.parametrize("error", [LLMTimeoutError("too slow"), TransientLLMError("not JSON")])
def test_one_slow_or_odd_document_does_not_hold_up_the_others(
    db: Engine, real: Settings, clock: Clock, error: Exception
) -> None:
    _drop(real, "02791234")
    _drop(real, "02791235")
    worker, _ = _worker(real, db, clock, [error, result()])
    worker.tick()
    assert worker.tick() == 2
    assert sorted(str(r["status"]) for r in all_rows(db)) == ["pending", "success"]


def test_a_swapped_pdf_is_still_the_reason(db: Engine, real: Settings, clock: Clock) -> None:
    pdf = _drop(real, "02791234")
    worker, client = _worker(real, db, clock, [])

    def swap(**_kw: Any) -> Any:
        make_text_pdf(pdf, ["another PDF"])
        raise ProviderUnavailable("http_401: no")

    client.generate = swap  # type: ignore[method-assign]
    worker.tick()
    worker.tick()
    row = all_rows(db)[0]
    assert (row["status"], row["last_error"]) == ("failed", "file_changed: 02791234")


# --- the judge ---


def _grade() -> LLMResult[Faithfulness]:
    parsed = Faithfulness(faithfulness=5, unsupported_claims=[], tone_issues=[], notes="")
    return LLMResult(
        parsed=parsed,
        raw=parsed.model_dump_json(),
        usage=Usage(1, 1, 0),
        latency_ms=1,
        model="judge",
        provider="anthropic",
        request_id="r",
    )


def _due(db: Engine) -> None:
    with db.begin() as c:
        c.execute(
            text("update documents set judge_after = now() - interval '1 s' where status='success'")
        )


def test_the_judge_waits_too_and_keeps_its_attempts(
    db: Engine, real: Settings, clock: Clock
) -> None:
    real.judge_sample_rate = 1.0
    _drop(real, "02791234")
    judge = FakeLLMClient([*[ProviderUnavailable("http_401: no") for _ in range(4)], _grade()])
    worker, _ = _worker(real, db, clock, [result(), result()], judge)
    worker.tick()
    worker.tick()
    _due(db)
    for n in range(1, 5):
        with capture_logs() as logs:
            worker.tick()
            worker.tick()
        assert len(judge.calls) == n
        assert events(logs, "provider_cannot_be_used")[0]["work"] == "judge"
        assert [e["event"] for e in logs if e["log_level"] == "error"] == [
            "provider_cannot_be_used"
        ]
        row = all_rows(db)[0]
        assert row["judge_attempts"] == 0 and row["judge_after"] is not None
        assert row["status"] == "success"
        clock.now += 300
    _drop(real, "02791235")  # the judge's trouble does not keep the summaries back
    worker.tick()
    with db.connect() as c:
        grades = c.execute(
            select(eval_results.c.score).where(eval_results.c.check_name == "faithfulness")
        ).scalars()
        assert [int(g) for g in grades] == [5]


def test_the_judge_makes_no_call_while_the_provider_is_busy(
    db: Engine, real: Settings, clock: Clock
) -> None:
    real.judge_sample_rate = 1.0
    _drop(real, "02791234")
    judge = FakeLLMClient([_grade()])
    worker, _ = _worker(real, db, clock, [result(), ProviderBusy(BUSY), result()], judge)
    worker.tick()
    worker.tick()
    _drop(real, "02791235")
    worker.tick()
    _due(db)
    worker.tick()
    assert judge.calls == []
    clock.now += 5 * MINUTE
    worker.tick()
    assert len(judge.calls) == 1
