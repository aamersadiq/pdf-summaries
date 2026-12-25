"""One document through the worker into the running Langfuse, read back by API.

Opt-in: ``docker compose up -d``, then ``pytest -m live tests/tracing``. No model is called.
The database is a throwaway one and the folders are temporary. Only Langfuse's keys and port
are read from ``.env``. The review tests use their own queue, never the real one. They delete
their queue items, scores and traces; the API cannot delete the queue itself or the
``review_decision`` score config, so those stay (and are used again by the next run).
"""

import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from dotenv import dotenv_values
from langfuse._client.resource_manager import LangfuseResourceManager
from langfuse.api import CreateScoreRequest, ScoreDataType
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
from pdfsum.review.service import REVIEW_SCORE, summary_code
from pdfsum.review.sync import ReviewSync
from pdfsum.summarise.schema import Fact, SectionNotes
from pdfsum.tracing.langfuse_setup import find_queue
from pdfsum.tracing.langfuse_tracer import LangfuseTracer, make_tracer

pytestmark = [pytest.mark.live, pytest.mark.integration]

CALL_SECONDS = 0.4
QUEUE = "pdfsum live test queue"  # never the real one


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
    # The SDK keeps one client per public key, and the test before this one shut it down.
    LangfuseResourceManager.reset()
    folders.prompts_dir = ROOT / "prompts"
    folders.langfuse_enabled = True
    # LANGFUSE_HOST in .env is the compose address; from this machine it is the published port.
    folders.langfuse_host = f"http://localhost:{env.get('LANGFUSE_WEB_PORT') or 3000}"
    folders.langfuse_public_key = public
    folders.langfuse_secret_key = SecretStr(secret)
    folders.langfuse_review_queue = QUEUE
    folders.tone_denylist_file = ROOT / "config" / "tone_denylist.txt"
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
        # The test queue may not exist yet; everything else must work.
        assert {e["op"] for e in events(logs, "langfuse_unavailable")} <= {"add_to_review_queue"}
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

        with capture_logs() as logs:  # no such queue: reported, not raised
            tracer._review_queue, tracer._queue_id = "a queue nobody made", None
            assert tracer.add_to_review_queue(trace_id) is False
        assert [e["op"] for e in events(logs, "langfuse_unavailable")] == ["add_to_review_queue"]
    finally:
        queue = find_queue(tracer._client.api, QUEUE)
        mine = {r["langfuse_trace_id"] for r in all_rows(db)} - {None}
        _remove(tracer, queue.id if queue else None, mine)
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


# --- review ---

BAD = ["Revenue was $99m.", "Profit was $1m.", "No dividend."]


@pytest.fixture
def review(live: Settings, pg_url: str, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """The live settings, also as the environment that the CLI reads."""
    monkeypatch.chdir(live.input_dir)  # so the repo's own .env is not read
    for name, value in {
        "DATABASE_URL": pg_url,
        "LANGFUSE_ENABLED": "true",
        "LANGFUSE_HOST": live.langfuse_host,
        "LANGFUSE_PUBLIC_KEY": live.langfuse_public_key,
        "LANGFUSE_SECRET_KEY": live.langfuse_secret_key.get_secret_value(),
        "LANGFUSE_REVIEW_QUEUE": QUEUE,
    }.items():
        monkeypatch.setenv(name, value)
    return live


def test_live_review_round_trip(db: Engine, review: Settings) -> None:
    _cli("langfuse", "setup")
    assert _cli("langfuse", "setup").count("already there") == 2

    tracer = make_tracer(review)
    assert isinstance(tracer, LangfuseTracer)
    api = tracer._client.api
    configs = [c for c in api.score_configs.get(limit=100).data if c.name == REVIEW_SCORE]
    assert len([c for c in configs if not c.is_archived]) == 1
    queues = [q for q in api.annotation_queues.list_queues(limit=100).data if q.name == QUEUE]
    (queue,) = queues

    # Four held documents, one per way of deciding.
    ways = ["approve", "edited", "cli", "rerun"]
    for n, way in enumerate(ways):
        make_text_pdf(review.input_dir / f"{way}_0279000{n}.pdf", [f"{way}. {SOURCE}"])
    client = FakeLLMClient([result(BAD) for _ in range(5)])
    summariser = LLMSummariser(review, client, MODEL, load_prices(ROOT / "config" / "prices.yaml"))
    worker = Worker(review, db, summariser, tracer)
    traces: dict[str, str] = {}
    try:
        with capture_logs() as logs:
            worker.tick()
            assert worker.tick() == 4
        assert events(logs, "langfuse_unavailable") == []
        rows = {str(r["original_name"]).split("_")[0]: r for r in all_rows(db)}
        traces = {way: rows[way]["langfuse_trace_id"] for way in ways}
        assert all(r["review_queued_at"] and not r["is_published"] for r in rows.values())

        # In the queue, once each, with the check scores.
        items = api.annotation_queues.list_queue_items(queue.id, limit=100).data
        queued = [i.object_id for i in items if i.object_id in traces.values()]
        assert sorted(queued) == sorted(traces.values())
        assert tracer.queued_traces(datetime.now(UTC) - timedelta(hours=1)) >= set(queued)  # type: ignore[operator]
        tracer.flush()
        scores = _wait_for(
            lambda: api.scores.get_many(trace_id=traces["approve"], fields="details").data,
            lambda found: len(found) >= 3,
        )
        by_name = {s.name: s for s in scores}
        assert (by_name["format"].value, by_name["tone"].value) == (True, True)
        assert by_name["numbers"].value == "fail"
        assert "$99m" in (by_name["numbers"].comment or "")

        # This test cannot click in the web page, so it sends its decisions through the API.
        sync = ReviewSync(db, tracer, accept_api_scores=True)
        assert sync.run() == 0  # nobody decided anything yet

        # The CLI's decision is shown in Langfuse and never applied again.
        code = _cli("review", "show", str(rows["cli"]["id"])).split("--code ")[1].strip()
        assert code == summary_code(SimpleNamespace(**rows["cli"]))
        _cli("review", "approve", str(rows["cli"]["id"]), "--code", code, "--note", "by hand")
        # Decisions in Langfuse; "edited" is approved, then changed to reject.
        for way, value in (("approve", "approve"), ("rerun", "rerun"), ("edited", "approve")):
            tracer.score(
                trace_id=traces[way],
                name=REVIEW_SCORE,
                value=value,
                comment=f"live {way}",
            )
        tracer.flush()
        many = [uuid4().hex for _ in range(46)] + list(traces.values())  # a full read of 50
        seen = _wait_for(
            lambda: {s.trace_id: s for s in tracer.review_decisions(many) or []},
            lambda found: len(found) == 4,
        )
        assert set(seen) == set(traces.values())
        assert {(s.source, s.data_type, s.subject) for s in seen.values()} == {
            ("API", "CATEGORICAL", "trace")
        }
        assert (seen[traces["cli"]].value, seen[traces["cli"]].comment) == ("approve", "by hand")
        first = seen[traces["edited"]]
        # The web page's edit keeps the score's timestamp. It has to: when two versions differ in
        # it, Langfuse can go on listing the one with the later timestamp, whichever is newer.
        (stored,) = api.scores.get_many(trace_id=first.trace_id, name=REVIEW_SCORE).data
        api.scores.create(
            request=[
                CreateScoreRequest(
                    id=first.score_id,
                    trace_id=first.trace_id,
                    name=REVIEW_SCORE,
                    value="reject",
                    data_type=ScoreDataType.CATEGORICAL,
                    timestamp=stored.timestamp,
                )
            ]
        )
        (edited,) = _wait_for(
            lambda: tracer.review_decisions([traces["edited"]]) or [first],
            lambda found: found[0].value == "reject",
        )
        assert edited.score_id == first.score_id
        assert edited.updated_at > first.updated_at

        # The worker's own, strict sync takes none of them: a program sent them.
        with capture_logs() as logs:
            assert ReviewSync(db, tracer).run() == 0
        ignored = events(logs, "review_score_ignored")
        assert len(ignored) >= 3 and {e["reason"] for e in ignored} == {"not_a_reviewers_score"}
        assert sum(r["review_state"] == "pending_review" for r in all_rows(db)) == 3

        with capture_logs() as logs:
            assert sync.run() == 3
        assert events(logs, "review_sync_failed") == []
        rows = {str(r["original_name"]).split("_")[0]: r for r in all_rows(db)}
        assert {w: (r["review_state"], r["is_published"]) for w, r in rows.items()} == {
            "approve": ("approved", True),
            "edited": ("rejected", False),
            "cli": ("approved", True),
            "rerun": ("not_needed", False),
        }
        assert rows["approve"]["review_note"] == "live approve"
        assert rows["cli"]["review_decision_score_id"] is None

        # The rerun is held again on a new trace; the old decision does not touch it.
        worker.tick()
        rows = {str(r["original_name"]).split("_")[0]: r for r in all_rows(db)}
        assert rows["rerun"]["review_state"] == "pending_review"
        traces["again"] = rows["rerun"]["langfuse_trace_id"]
        assert traces["again"] != traces["rerun"] and rows["rerun"]["review_queued_at"]
        assert sync.run() == 0
    finally:
        _remove(tracer, queue.id, set(traces.values()))
        tracer.shutdown()


def _cli(*args: str) -> str:
    """The command as a person runs it: its own process, so its own Langfuse client."""
    done = subprocess.run(
        [sys.executable, "-m", "pdfsum.cli", *args], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def _remove(tracer: LangfuseTracer, queue_id: str | None, traces: set[str]) -> None:
    """Delete what this test made: only things on ``traces``, the ids its own worker got."""
    if not traces:
        return
    tracer.flush()
    api = tracer._client.api
    if queue_id is not None:
        for item in api.annotation_queues.list_queue_items(queue_id, limit=100).data:
            if item.object_id in traces:
                api.annotation_queues.delete_queue_item(queue_id, item.id)
    for score in api.scores.get_many(trace_id=",".join(traces), fields="subject", limit=100).data:
        # Checked again here: a filter that did nothing would list the whole project.
        if score.subject is not None and score.subject.id in traces:
            api.scores.delete(score.id)
    api.trace.delete_multiple(trace_ids=sorted(traces))
