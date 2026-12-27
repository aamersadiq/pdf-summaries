"""At the spending limit the worker starts nothing that costs money, and loses nothing."""

import random
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs
from tests.fixtures.pdfs import make_text_pdf
from tests.pipeline.helpers import all_rows, events, names
from tests.tracing.helpers import MODEL, ROOT, SOURCE, result

from pdfsum.config import Settings
from pdfsum.evals.judge import Faithfulness
from pdfsum.evals.online import Judge
from pdfsum.llm.costs import Prices, load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pipeline import spending
from pdfsum.pipeline.worker import (
    LLMSummariser,
    ProviderNotReady,
    Worker,
    make_summarise,
)

PRICES: Prices = load_prices(ROOT / "config" / "prices.yaml")
# ``result()`` uses 1000 input, 200 output and 50 cached tokens: US$0.004005.
ONE_CALL = Decimal("0.004005")
integration = pytest.mark.integration


class PaidClient(FakeLLMClient):
    provider = "anthropic"


@pytest.fixture
def real(folders: Settings) -> Settings:
    folders.prompts_dir = ROOT / "prompts"
    folders.prices_file = ROOT / "config" / "prices.yaml"
    folders.tone_denylist_file = ROOT / "config" / "tone_denylist.txt"
    folders.judge_sample_rate = 0
    return folders


def _worker(
    settings: Settings, db: Engine, client: FakeLLMClient, judge: FakeLLMClient | None = None
) -> Worker:
    judging = Judge(judge, MODEL, PRICES, random.Random(1)) if judge is not None else None
    return Worker(settings, db, LLMSummariser(settings, client, MODEL, PRICES), judge=judging)


def _drop(settings: Settings, asx_id: str) -> Path:
    return make_text_pdf(settings.input_dir / f"BHP_{asx_id}.pdf", [f"{SOURCE} {asx_id}"])


def _state(db: Engine) -> list[tuple[str, int, str | None]]:
    return sorted((str(r["status"]), r["attempts"], r["last_error"]) for r in all_rows(db))


@integration
def test_the_worker_stops_between_two_documents_and_loses_nothing(
    db: Engine, real: Settings
) -> None:
    real.live_daily_limit_usd = ONE_CALL  # equal is reached
    for n in range(4, 7):
        _drop(real, f"0279123{n}")
    client = PaidClient([result()] * 3)
    worker = _worker(real, db, client)
    worker.tick()
    with capture_logs() as logs:
        assert worker.tick() == 1
        assert [worker.tick() for _ in range(3)] == [0, 0, 0]
    assert len(client.calls) == 1
    assert _state(db) == [("pending", 0, None), ("pending", 0, None), ("success", 1, None)]
    assert len(names(real.input_dir)) == 2 and names(real.failed_dir) == []
    (error,) = events(logs, "spending_limit_reached")  # once, not on every tick
    assert (error["log_level"], error["limit"]) == ("error", "daily")
    assert (error["spent_usd"], error["limit_usd"]) == ("0.004005", "0.004005")
    assert "LIVE_DAILY_LIMIT_USD" in error["hint"]

    # Later: the calls so far were made in an earlier month.
    with db.begin() as c:
        c.execute(text("update llm_calls set created_at = created_at - interval '40 days'"))
    real.live_daily_limit_usd = Decimal(5)
    with capture_logs() as logs:
        assert worker.tick() == 2
        worker.tick()
    assert len(events(logs, "spending_limit_over")) == 1
    assert {s for s, _, _ in _state(db)} == {"success"}


@integration
def test_a_restarted_worker_still_knows_the_spend(db: Engine, real: Settings) -> None:
    real.live_monthly_limit_usd = ONE_CALL
    _drop(real, "02791234")
    first = _worker(real, db, PaidClient([result()]))
    first.tick()
    assert first.tick() == 1
    _drop(real, "02791235")
    client = PaidClient([])
    second = _worker(real, db, client)
    with capture_logs() as logs:
        second.tick()
        assert second.tick() == 0
    assert client.calls == []
    (error,) = events(logs, "spending_limit_reached")
    assert error["limit"] == "monthly" and "LIVE_MONTHLY_LIMIT_USD" in error["hint"]


@integration
def test_a_free_model_is_not_limited(db: Engine, real: Settings) -> None:
    """Say, the limit was reached with Claude and the worker was then set to Ollama."""
    _drop(real, "02791234")
    paid = _worker(real, db, PaidClient([result()]))
    paid.tick()
    paid.tick()
    real.live_daily_limit_usd = ONE_CALL
    _drop(real, "02791235")
    free = _worker(real, db, FakeLLMClient([result()]))
    free.tick()
    assert free.tick() == 1


@integration
def test_the_judge_keeps_the_limit_too(db: Engine, real: Settings) -> None:
    real.judge_sample_rate = 1
    real.live_daily_limit_usd = ONE_CALL
    _drop(real, "02791234")
    judge = PaidClient(
        [Faithfulness(faithfulness=5, unsupported_claims=[], tone_issues=[], notes="")]
    )
    worker = _worker(real, db, PaidClient([result()]), judge)
    worker.tick()
    assert worker.tick() == 1
    with db.begin() as c:  # a new summary is not due at once
        c.execute(text("update documents set judge_after = now() - interval '1 s'"))
    worker.tick()
    assert judge.calls == []
    assert all_rows(db)[0]["judge_after"] is not None  # still due
    real.live_daily_limit_usd = Decimal(5)
    worker.tick()
    assert len(judge.calls) == 1


@integration
def test_nothing_is_started_when_the_spend_cannot_be_read(
    db: Engine, real: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_conn: Any) -> Any:
        raise OperationalError("select", {}, Exception("gone"))

    real.judge_sample_rate = 1
    _drop(real, "02791234")
    client = PaidClient([])
    judge = PaidClient([])
    worker = _worker(real, db, client, judge)
    monkeypatch.setattr(spending, "read_live_spend", broken)
    with capture_logs() as logs:
        worker.tick()
        assert worker.tick() == 0  # and it does not raise
    assert events(logs, "spend_not_read")
    assert client.calls == [] and judge.calls == []
    assert _state(db) == [("pending", 0, None)]


@integration
def test_one_file_by_hand_keeps_the_limit(db: Engine, real: Settings) -> None:
    real.live_daily_limit_usd = ONE_CALL
    client = PaidClient([result()])
    worker = _worker(real, db, client)
    assert worker.process_file(_drop(real, "02791234")).status == "success"
    assert worker.spending_stopped is None
    done = worker.process_file(_drop(real, "02791235"))
    assert (done.status, done.last_error) == ("pending", None)
    assert worker.spending_stopped is not None and "daily" in worker.spending_stopped
    assert len(client.calls) == 1


@pytest.mark.parametrize("which", ["summary_model", "judge_model"])
def test_a_claude_model_without_a_price_does_not_start(real: Settings, which: str) -> None:
    """Its calls would count as US$0, and the limit would never be reached."""
    real.llm_provider = "anthropic"
    real.anthropic_api_key = type(real.anthropic_api_key)("test")
    make_summarise(real)
    setattr(real, which, "claude-unlisted")
    with pytest.raises(ProviderNotReady, match=r"claude-unlisted.*price"):
        make_summarise(real)


def test_an_ollama_model_needs_no_price(real: Settings) -> None:
    real.llm_provider = "ollama"
    make_summarise(real)
