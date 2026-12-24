"""One document through the worker into the running Langfuse, read back by API.

Opt-in: ``docker compose up -d``, then ``pytest -m live tests/tracing``. No model is called.
The database is a throwaway one and the folders are temporary. Only Langfuse's keys and port
are read from ``.env``. The test leaves one trace (tag ``provider:fake``) in Langfuse.
"""

import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dotenv import dotenv_values
from pydantic import BaseModel, SecretStr
from sqlalchemy import Engine, select
from structlog.testing import capture_logs
from tests.fixtures.pdfs import make_text_pdf
from tests.pipeline.helpers import all_rows, events
from tests.tracing.helpers import MODEL, ROOT, SOURCE, result

from pdfsum.config import Settings
from pdfsum.db.schema import llm_calls
from pdfsum.llm.base import LLMResult, SchemaError
from pdfsum.llm.costs import load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pipeline.worker import LLMSummariser, Worker
from pdfsum.summarise.schema import Fact, SectionNotes
from pdfsum.tracing.langfuse_tracer import LangfuseTracer, make_tracer

pytestmark = [pytest.mark.live, pytest.mark.integration]

CALL_SECONDS = 0.4


class SlowFake(FakeLLMClient):
    """Each scripted answer takes a known time, so latencies can be checked."""

    def generate(self, **kw: Any) -> Any:
        time.sleep(CALL_SECONDS)
        return super().generate(**kw)


@pytest.fixture
def live(folders: Settings) -> Settings:
    env = dotenv_values(ROOT / ".env")
    public, secret = env.get("LANGFUSE_PUBLIC_KEY"), env.get("LANGFUSE_SECRET_KEY")
    if not public or not secret:
        pytest.skip("no Langfuse keys in .env")
    folders.prompts_dir = ROOT / "prompts"
    folders.langfuse_enabled = True
    # LANGFUSE_HOST in .env is the compose address; from this machine it is the published port.
    folders.langfuse_host = f"http://localhost:{env.get('LANGFUSE_WEB_PORT') or 3000}"
    folders.langfuse_public_key = public
    folders.langfuse_secret_key = SecretStr(secret)
    return folders


def _wait_for[T](read: Callable[[], T], done: Callable[[T], bool], seconds: float = 90) -> T:
    """Langfuse stores what it receives a little later: ask until it is there."""
    deadline = time.monotonic() + seconds
    while not done(value := read()) and time.monotonic() < deadline:
        time.sleep(1)
    return value


def test_live_trace_visible(db: Engine, live: Settings) -> None:
    pdf_id = "02791234"
    pdf = make_text_pdf(
        live.input_dir / f"BHP_{pdf_id}.pdf", [f"page {i}. {SOURCE}" for i in range(2)]
    )
    note = SectionNotes(first_page=1, last_page=1, facts=[Fact(text="x", figures=[], page=1)])
    script: list[BaseModel | LLMResult[Any] | Exception] = [
        SchemaError("{oops", "not valid"),
        note,
        note,
        result(["Revenue was $99m.", "Profit was $1m.", "No dividend."]),  # $99m: held
    ]
    summariser = LLMSummariser(
        live,
        SlowFake(script, max_pages=1),
        MODEL,
        load_prices(ROOT / "config" / "prices.yaml"),
    )
    tracer = make_tracer(live)
    assert isinstance(tracer, LangfuseTracer)
    started = datetime.now(UTC)
    try:
        worker = Worker(live, db, summariser, tracer)
        with capture_logs() as logs:
            worker.tick()
            assert worker.tick() == 1
            tracer.flush()
        assert events(logs, "langfuse_unavailable") == []
        (row,) = all_rows(db)
        trace_id = row["langfuse_trace_id"]
        print(f"trace {trace_id}")
        api = tracer._client.api

        seen = _wait_for(
            lambda: (
                api.observations.get_many(
                    trace_id=trace_id,
                    limit=100,
                    fields="core,basic,time,io,metadata,model,usage,metrics,trace_context",
                    from_start_time=started - timedelta(minutes=5),
                ).data
            ),
            lambda found: len(found) >= 14,
        )
        _check_tree(seen, row, Path(live.processed_dir / f"{row['id']}_{pdf.name}"))
        with db.connect() as c:
            calls = list(c.execute(select(llm_calls).order_by(llm_calls.c.created_at)))
        generations = {o.id: o for o in seen if o.type == "GENERATION"}
        assert {c.langfuse_observation_id for c in calls} == set(generations)
        for call in calls:
            assert call.langfuse_trace_id == trace_id
            shown = generations[call.langfuse_observation_id].total_cost or 0
            assert shown == pytest.approx(float(call.cost_usd or 0))

        _check_scores(tracer, trace_id, started)

        with capture_logs() as logs:  # no such queue: reported, not raised
            tracer._review_queue = "a queue nobody made"
            tracer.add_to_review_queue(trace_id)
        assert [e["op"] for e in events(logs, "langfuse_unavailable")] == ["add_to_review_queue"]
    finally:
        tracer.shutdown()


def _check_tree(seen: list[Any], row: Mapping[Any, Any], moved: Path) -> None:
    by_id = {o.id: o for o in seen}
    tree = sorted(
        (by_id[o.parent_observation_id].name if o.parent_observation_id else None, o.name)
        for o in seen
        if o.parent_observation_id
    )
    top = "summarise-document"
    assert tree == sorted(
        [(top, n) for n in ("register", "claim", "summarise", "checks", "save", "move")]
        + [("checks", n) for n in ("format", "numbers", "tone")]
        + [("summarise", "section 1 (pages 1-1)")]
        + [("summarise", "section 2 (pages 2-2)")]
        + [("summarise", _retried(seen))]
        + [("summarise", "combine")]
    )
    (root,) = [o for o in seen if o.parent_observation_id is None]
    assert root.name == root.trace_name == top
    for o in seen:
        assert o.session_id == str(row["id"])
        assert o.end_time is not None and root.start_time <= o.start_time <= o.end_time
    assert set(root.tags or []) == {"provider:fake", "held-for-review"}
    metadata = {k: str(v) for k, v in (root.metadata or {}).items()}
    for key, value in {
        "document_id": row["id"],
        "asx_announcement_id": "02791234",
        "attempt": 1,
        "provider": "fake",
        "model": MODEL,
        "prompt_version": row["prompt_version"],
        "page_count": 2,
        "content_sha256": row["content_sha256"],
        "announcement_type": "results",
        "outcome": "held",
        "pdf_path": moved,
    }.items():
        assert metadata[key].strip('"').replace("\\\\", "\\") == str(value), key

    for o in (o for o in seen if o.type == "GENERATION"):
        assert o.latency is not None
        assert CALL_SECONDS * 0.9 <= o.latency < CALL_SECONDS + 1, o.name
        assert o.input
    (failed,) = [o for o in seen if o.type == "GENERATION" and o.level == "ERROR"]
    assert failed.status_message == "SchemaError: not valid"
    (combine,) = [o for o in seen if o.name == "combine"]
    assert combine.model == MODEL
    usage = combine.usage_details or {}
    assert (usage["input"], usage["output"], usage["cache_read_input_tokens"]) == (1000, 200, 50)
    assert combine.total_cost and combine.total_cost > 0


def _retried(seen: list[Any]) -> str:
    """The section whose first answer was invalid: threads decide which one gets it."""
    (name,) = [str(o.name) for o in seen if o.type == "GENERATION" and o.level == "ERROR"]
    return name


def _check_scores(tracer: LangfuseTracer, trace_id: str, since: datetime) -> None:
    """A decision sent as a score can be read back. The score is removed again."""
    tracer.score(trace_id=trace_id, name="review_decision", value="approve", comment="live test")
    tracer.flush()
    found = _wait_for(
        lambda: [s for s in tracer.review_decisions_since(since) if s.trace_id == trace_id],
        bool,
    )
    (score,) = found
    assert (score.value, score.comment) == ("approve", "live test")
    assert abs((score.created_at - since).total_seconds()) < 300
    tracer._client.api.scores.delete(score.score_id)
