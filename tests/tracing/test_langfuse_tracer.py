"""The Langfuse tracer on its own: tree, timings, metadata, tags, scores and faults."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from langfuse import LangfuseGeneration, LangfuseSpan
from langfuse._client import propagation
from langfuse.api import NotFoundError, ScoreSource
from opentelemetry import trace as otel_trace
from structlog.testing import capture_logs
from tests.tracing.helpers import (
    MODEL,
    Broken,
    Recorder,
    attr,
    hanging,
    level,
    meta,
    parent_name,
    result,
    tags,
)

from pdfsum.llm.base import CallMeta, Usage
from pdfsum.tracing import langfuse_tracer
from pdfsum.tracing.langfuse_tracer import LangfuseTracer
from pdfsum.tracing.tracer import Experiment, TraceHandle, Tracer

DOC = UUID("11111111-2222-3333-4444-555555555555")
SHA = "ab" * 32


def _trace(tracer: Tracer, **kw: Any) -> AbstractContextManager[TraceHandle]:
    args: dict[str, Any] = {
        "document_id": DOC,
        "asx_id": "02791234",
        "attempt": 2,
        "provider": "anthropic",
        "model": MODEL,
        "prompt_version": "v1",
        "sha256": SHA,
        "original_name": "BHP.pdf",
        **kw,
    }
    return tracer.document_trace(**args)


def _judge_trace(tracer: Tracer) -> AbstractContextManager[TraceHandle]:
    return tracer.judge_trace(
        document_id=DOC,
        document_trace_id="ab" * 16,
        asx_id="02791234",
        attempt=1,
        provider="anthropic",
        model="claude-opus-5-5",
        prompt_version="v3",
        sha256=SHA,
        original_name="BHP.pdf",
    )


def _eval_trace(tracer: Tracer, experiment: Experiment) -> AbstractContextManager[TraceHandle]:
    return tracer.eval_case_trace(
        experiment=experiment,
        case_id="results-001",
        item_id="asx-summaries-eval-results-001",
        item_input={"case_id": "results-001"},
        expected_output={"must_include": []},
        reviewed=True,
        provider="anthropic",
        model=MODEL,
        prompt_version="v1",
        sha256=SHA,
    )


@pytest.fixture
def rec() -> Recorder:
    return Recorder()


def test_trace_carries_session_tags_and_metadata(rec: Recorder) -> None:
    with _trace(rec.tracer) as trace:
        trace.update(page_count=7)
        trace.attach_pdf(Path("in/BHP.pdf"))
        trace.attach_pdf(Path("done/BHP.pdf"))
        with trace.span("claim", attempt=2):
            pass
        trace.finish("published", output={"headline": "x"})

    root, claim = rec.one("summarise-document"), rec.one("claim")
    assert root.parent is None
    assert trace.trace_id == f"{root.context.trace_id:032x}"
    for span in (root, claim):
        assert attr(span, "session.id") == str(DOC)
        assert attr(span, "langfuse.trace.name") == "summarise-document"
        assert tags(span) == ["provider:anthropic"]
    expected = {
        "document_id": str(DOC),
        "asx_announcement_id": "02791234",
        "attempt": 2,
        "provider": "anthropic",
        "model": MODEL,
        "prompt_version": "v1",
        "content_sha256": SHA,
        "page_count": 7,
        "pdf_path": str(Path("done/BHP.pdf")),
        "outcome": "published",
    }
    assert {k: meta(root, k) for k in expected} == expected
    assert json.loads(attr(root, "langfuse.observation.output")) == {"headline": "x"}
    assert level(root) is None


def test_judge_trace_is_apart_but_in_the_same_session(rec: Recorder) -> None:
    with _trace(rec.tracer), _judge_trace(rec.tracer) as judging:
        judging.finish("graded", output={"faithfulness": 4})
    document, judge = rec.one("summarise-document"), rec.one("judge-summary")
    assert judge.parent is None and judge.context.trace_id != document.context.trace_id
    assert attr(judge, "session.id") == attr(document, "session.id") == str(DOC)
    assert attr(judge, "langfuse.trace.name") == "judge-summary"
    expected = {
        "document_id": str(DOC),
        "document_trace_id": "ab" * 16,
        "model": "claude-opus-5-5",
        "prompt_version": "v3",
        "outcome": "graded",
    }
    assert {k: meta(judge, k) for k in expected} == expected
    assert tags(judge) == ["provider:anthropic"]


def test_eval_case_trace_is_an_item_of_the_experiment(rec: Recorder) -> None:
    """The attributes are how Langfuse 4 knows an experiment; there is no call to make one."""
    datasets = SimpleNamespace(get=lambda name, request_options: SimpleNamespace(id=f"id-{name}"))
    client: Any = rec.client
    client.api = SimpleNamespace(datasets=datasets)
    experiment = rec.tracer.experiment(
        dataset="set", experiment_id="run-id", name="v1-model-1", metadata={"model": MODEL}
    )
    assert experiment.dataset_id == "id-set"
    with _eval_trace(rec.tracer, experiment) as trace:
        with trace.span("summarise") as step:
            step.generation("single", model="m", prompt="p").succeed(result(), Decimal(0))
        trace.generation("judge", model="j", prompt="p", prompt_version="v7").fail("e", "E")
        trace.finish("evaluated")

    spans = rec.spans()
    root = rec.one("eval-case")
    assert root.parent is None and len(spans) == 4
    prefix = "langfuse.experiment."
    for span in spans:
        assert attr(span, f"{prefix}id") == "run-id"
        assert attr(span, f"{prefix}name") == "v1-model-1"
        assert attr(span, f"{prefix}dataset.id") == "id-set"
        assert attr(span, f"{prefix}item.id") == "asx-summaries-eval-results-001"
        assert attr(span, f"{prefix}item.root_observation_id") == f"{root.context.span_id:016x}"
        assert attr(span, "langfuse.environment") == "sdk-experiment"
        assert attr(span, "session.id") is None
    assert json.loads(attr(root, f"{prefix}item.expected_output")) == {"must_include": []}
    assert meta(rec.one("judge"), "prompt_version") == "v7"
    assert meta(rec.one("single"), "prompt_version") == "v1"

    with _trace(rec.tracer):
        pass
    assert attr(rec.one("summarise-document"), f"{prefix}id") is None


def test_an_experiment_score_goes_on_the_run(rec: Recorder) -> None:
    experiment = Experiment("run-id", "n", None, {})
    rec.tracer.score_experiment(experiment, name="gate_passed", value=False, comment="why")
    (score,) = rec.scores
    assert (score["dataset_run_id"], score["value"], score["comment"]) == ("run-id", False, "why")
    assert score["data_type"] == "BOOLEAN" and "trace_id" not in score


def test_a_dataset_that_is_not_there_is_said_once(rec: Recorder) -> None:
    def missing(name: str, request_options: Any) -> None:
        raise NotFoundError(body="no")

    client: Any = rec.client
    client.api = SimpleNamespace(datasets=SimpleNamespace(get=missing))
    with capture_logs() as logs:
        made = rec.tracer.experiment(dataset="d", experiment_id="e", name="n", metadata={})
    assert made.dataset_id is None
    assert [e["event"] for e in logs] == ["eval_dataset_missing"]


def test_a_hanging_dataset_lookup_is_left_behind() -> None:
    rec = Recorder(wait_seconds=0.2)
    client: Any = rec.client
    with hanging() as hang:
        client.api = SimpleNamespace(datasets=SimpleNamespace(get=hang))
        started = time.monotonic()
        made = rec.tracer.experiment(dataset="d", experiment_id="e", name="n", metadata={})
        assert made.dataset_id is None and time.monotonic() - started < 2


def test_trace_ids_are_random_even_for_the_same_attempt(rec: Recorder) -> None:
    ids = set()
    for _ in range(3):
        with _trace(rec.tracer) as trace:
            ids.add(trace.trace_id)
    assert len(ids) == 3 and None not in ids


@pytest.mark.parametrize(
    ("outcome", "tag", "expected_level"),
    [
        ("failed", "failed", "ERROR"),
        ("held", "held-for-review", None),
        ("claim_lost", None, "WARNING"),
        ("duplicate", None, None),
        ("graded", None, None),
        ("summary_changed", None, "WARNING"),
    ],
)
def test_outcome_sets_tag_and_level(
    rec: Recorder, outcome: Any, tag: str | None, expected_level: str | None
) -> None:
    with _trace(rec.tracer) as trace:
        trace.finish(outcome, error="why" if expected_level else None)
    root = rec.one("summarise-document")
    assert tags(root) == ["provider:anthropic", *([tag] if tag else [])]
    assert level(root) == expected_level
    assert meta(root, "outcome") == outcome


def test_an_escaping_exception_ends_the_trace_as_failed(rec: Recorder) -> None:
    with (
        pytest.raises(RuntimeError, match="database gone"),
        _trace(rec.tracer) as trace,
        trace.span("save"),
    ):
        raise RuntimeError("database gone")
    root, save = rec.one("summarise-document"), rec.one("save")
    assert "failed" in tags(root) and level(root) == level(save) == "ERROR"
    assert "database gone" in attr(root, "langfuse.observation.status_message")


def test_an_exception_after_the_outcome_keeps_the_outcome(rec: Recorder) -> None:
    """The summary is saved, then the move crashes: the attempt itself did not fail."""
    with pytest.raises(RuntimeError), _trace(rec.tracer) as trace:
        trace.finish("published")
        raise RuntimeError("late")
    root = rec.one("summarise-document")
    assert "failed" not in tags(root) and meta(root, "outcome") == "published"
    assert level(root) == "ERROR"


def test_generations_from_threads_nest_under_their_step_with_real_times(rec: Recorder) -> None:
    waits = [0.05, 0.25]

    with _trace(rec.tracer) as trace, trace.span("summarise") as step:

        def call(i: int) -> str | None:
            gen = step.generation(f"section {i}", model=MODEL, prompt=f"p{i}", pages=(i, i))
            time.sleep(waits[i])
            gen.succeed(result(), Decimal("0.004005"))
            return gen.observation_id

        with ThreadPoolExecutor(2) as pool:
            ids = list(pool.map(call, range(2)))

    spans = rec.spans()
    for i, wait in enumerate(waits):
        gen = rec.one(f"section {i}")
        assert parent_name(spans, gen) == "summarise"
        assert ids[i] == f"{gen.context.span_id:016x}"
        assert attr(gen, "session.id") == str(DOC)
        assert gen.start_time and gen.end_time
        took = (gen.end_time - gen.start_time) / 1e9
        assert wait * 0.9 <= took < wait + 1
    first, second = rec.one("section 0"), rec.one("section 1")
    assert first.end_time and second.start_time and second.start_time < first.end_time  # overlap


def test_generation_records_the_call(rec: Recorder) -> None:
    with _trace(rec.tracer) as trace, trace.span("summarise") as step:
        gen = step.generation("single", model=MODEL, prompt="the prompt", pages=(1, 3), kind="x")
        gen.succeed(result(), Decimal("0.004005"))
    span = rec.one("single")
    assert attr(span, "langfuse.observation.type") == "generation"
    assert attr(span, "langfuse.observation.model.name") == MODEL
    assert "the prompt" in attr(span, "langfuse.observation.input")
    assert "ABC half-year result" in attr(span, "langfuse.observation.output")
    assert json.loads(attr(span, "langfuse.observation.usage_details")) == {
        "input": 1000,
        "output": 200,
        "cache_read_input_tokens": 50,
    }
    assert json.loads(attr(span, "langfuse.observation.cost_details")) == {"total": 0.004005}
    assert meta(span, "pages") == "1-3" and meta(span, "content_sha256") == SHA
    assert meta(span, "prompt_version") == "v1" and meta(span, "provider") == "anthropic"
    assert meta(span, "provider_request_id") == "req_1" and meta(span, "kind") == "x"


def test_failed_call_is_a_generation_with_its_error(rec: Recorder) -> None:
    with _trace(rec.tracer) as trace:
        gen = trace.generation("single", model=MODEL, prompt="p")
        gen.fail("not JSON", "SchemaError", output="{oops")
    span = rec.one("single")
    assert level(span) == "ERROR"
    assert attr(span, "langfuse.observation.status_message") == "SchemaError: not JSON"
    assert attr(span, "langfuse.observation.output") == "{oops"
    assert meta(span, "error_type") == "SchemaError"


def test_failed_call_that_was_paid_for_shows_tokens_and_cost(rec: Recorder) -> None:
    call = CallMeta(Usage(100, 20, 5), MODEL, "anthropic", 700, "req_9")
    with _trace(rec.tracer) as trace:
        gen = trace.generation("single", model=MODEL, prompt="p")
        gen.fail("not JSON", "SchemaError", output="{oops", call=call, cost_usd=Decimal("0.0004"))
    span = rec.one("single")
    assert level(span) == "ERROR"
    assert json.loads(attr(span, "langfuse.observation.usage_details")) == {
        "input": 100,
        "output": 20,
        "cache_read_input_tokens": 5,
    }
    assert json.loads(attr(span, "langfuse.observation.cost_details")) == {"total": 0.0004}
    assert meta(span, "provider_request_id") == "req_9"
    assert meta(span, "error_type") == "SchemaError"


def test_other_libraries_spans_are_neither_sent_nor_parents(rec: Recorder) -> None:
    """Our provider is private: the global one is untouched and foreign spans stay out."""
    assert isinstance(otel_trace.get_tracer_provider(), otel_trace.ProxyTracerProvider)
    assert rec.client._resources is not None
    provider = rec.client._resources.tracer_provider
    assert provider is not None
    foreign = provider.get_tracer("some.http.library")
    with foreign.start_as_current_span("GET /"), _trace(rec.tracer) as trace:
        with trace.span("claim"):
            pass
    assert {s.name for s in rec.spans()} == {"summarise-document", "claim"}
    assert rec.one("summarise-document").parent is None


# --- faults ---


def _use_everything(tracer: Tracer) -> None:
    with _trace(tracer) as trace:
        trace.update(page_count=1)
        trace.attach_pdf(Path("x.pdf"))
        with trace.span("summarise", a=1) as step:
            step.generation("single", model="m", prompt="p").succeed(result(), Decimal(0))
            step.generation("single", model="m", prompt="p").fail("e", "E")
            step.update(b=2)
            step.error("bad")
        trace.generation("single", model="m", prompt="p").fail("e", "E")
        trace.finish("held", output={"a": 1})
    with _judge_trace(tracer) as judging:
        judging.generation("judge", model="m", prompt="p").fail("e", "E")
        judging.finish("failed", error="e")
    experiment = tracer.experiment(dataset="d", experiment_id="e", name="n", metadata={})
    assert experiment == Experiment("e", "n", None, {})
    with _eval_trace(tracer, experiment) as evaluating:
        evaluating.generation("judge", model="m", prompt="p").fail("e", "E")
        evaluating.finish("evaluated")
    tracer.score_experiment(experiment, name="gate_passed", value=False)
    tracer.score(trace_id="a" * 32, name="format", value=True)
    assert tracer.add_to_review_queue("a" * 32) is False
    assert tracer.queued_traces(datetime.now(UTC)) is None
    assert tracer.review_decisions(["a" * 32]) is None
    assert tracer.review_decisions_since(datetime.now(UTC)) == []
    tracer.flush()
    tracer.shutdown()


def test_every_method_survives_a_broken_sdk() -> None:
    client: Any = Broken()
    with capture_logs() as logs:
        _use_everything(LangfuseTracer(client, review_queue="q"))
    ops = {e["op"] for e in logs if e["event"] == "langfuse_unavailable"}
    assert {
        "document_trace",
        "judge_trace",
        "experiment",
        "eval_case_trace",
        "score",
        "add_to_review_queue",
        "review_decisions_since",
    } <= ops
    assert {"review_decisions", "queued_traces"} <= ops
    assert {"flush", "shutdown"} <= ops
    assert all(e["log_level"] == "warning" for e in logs)


def test_every_method_survives_an_sdk_that_breaks_after_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = Recorder(wait_seconds=0.2)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("broken later")

    for cls in (LangfuseSpan, LangfuseGeneration):
        for method in ("update", "end", "start_observation"):
            monkeypatch.setattr(cls, method, boom)
    with capture_logs() as logs:
        _use_everything(rec.tracer)
    assert {"update", "end", "span", "generation"} <= {
        e["op"] for e in logs if e["event"] == "langfuse_unavailable"
    }


@pytest.mark.parametrize(
    "junk", [None, 7, "", "xyz", "A" * 32, "a" * 31, "a" * 33, "0" * 32, "a" * 32 + "\n", "\x00"]
)
def test_only_well_formed_ids_are_passed_on(junk: Any) -> None:
    good = "ab" * 16
    with capture_logs() as logs:
        assert langfuse_tracer._valid_id(junk, 32) is None
        assert langfuse_tracer._valid_id(good, 32) == good
        assert langfuse_tracer._valid_id(good[:16], 16) == good[:16]
    assert [(e["event"], e["op"]) for e in logs] == [("langfuse_unavailable", "id")]


def test_a_hanging_sdk_call_is_cut_off() -> None:
    with hanging() as hang:
        client: Any = SimpleNamespace(
            flush=hang,
            shutdown=hang,
            api=SimpleNamespace(annotation_queues=SimpleNamespace(list_queues=hang)),
        )
        tracer = LangfuseTracer(client, review_queue="q", wait_seconds=0.1)
        start = time.monotonic()
        with capture_logs() as logs:
            tracer.add_to_review_queue("a" * 32)
            tracer.flush()
            tracer.shutdown()
        assert time.monotonic() - start < 2
    assert [e["op"] for e in logs] == ["add_to_review_queue", "flush", "shutdown"]


# --- scores and the queue ---

NOW = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)


class FakeApi:
    """Two pages of queues; items and scores as the test sets them."""

    def __init__(self) -> None:
        self.items: list[tuple[str, str, str]] = []
        self.queues = {1: ["Other"], 2: ["Summary review"]}
        self.queue_lists = 0
        self.item_pages: list[list[Any]] = []
        self.item_calls = 0
        self.score_pages: list[Any] = []
        self.score_calls: list[dict[str, Any]] = []
        self.add_error: Exception | None = None
        self.annotation_queues = SimpleNamespace(
            list_queues=self._list_queues,
            create_queue_item=self._create_item,
            list_queue_items=self._list_items,
        )
        self.scores = SimpleNamespace(get_many=self._scores)

    def _list_queues(self, *, page: int, **_k: Any) -> Any:
        self.queue_lists += 1
        return SimpleNamespace(
            data=[SimpleNamespace(id=f"id-{n}", name=n) for n in self.queues[page]],
            meta=SimpleNamespace(total_pages=2),
        )

    def _create_item(self, queue_id: str, *, object_id: str, object_type: str, **_k: Any) -> None:
        if self.add_error:
            raise self.add_error
        self.items.append((queue_id, object_id, str(object_type)))

    def _list_items(self, queue_id: str, *, page: int, **_k: Any) -> Any:
        self.item_calls += 1
        return SimpleNamespace(
            data=self.item_pages[page - 1],
            meta=SimpleNamespace(total_pages=len(self.item_pages)),
        )

    def _scores(self, **kw: Any) -> Any:
        self.score_calls.append(kw)
        return self.score_pages[len(self.score_calls) - 1]


def _with_api(api: FakeApi, queue: str = "Summary review") -> LangfuseTracer:
    client: Any = SimpleNamespace(api=api)
    return LangfuseTracer(client, review_queue=queue)


def test_add_to_review_queue_finds_the_queue_by_name_once() -> None:
    api = FakeApi()
    tracer = _with_api(api)
    assert tracer.add_to_review_queue("t1") is True
    assert tracer.add_to_review_queue("t2") is True
    assert api.items == [
        ("id-Summary review", "t1", "TRACE"),
        ("id-Summary review", "t2", "TRACE"),
    ]
    assert api.queue_lists == 2  # two pages, read once


def test_a_missing_queue_is_reported_and_used_once_it_appears() -> None:
    api = FakeApi()
    tracer = _with_api(api, "Later")
    with capture_logs() as logs:
        assert tracer.add_to_review_queue("t1") is False
    assert api.items == []
    (entry,) = logs
    assert entry["op"] == "add_to_review_queue"
    assert "Later" in entry["error"] and "pdfsum langfuse setup" in entry["error"]
    api.queues[1].append("Later")
    assert tracer.add_to_review_queue("t1") is True


def test_a_queue_that_was_replaced_is_looked_up_again() -> None:
    api = FakeApi()
    tracer = _with_api(api)
    assert tracer.add_to_review_queue("t1") is True
    api.add_error = RuntimeError("404 queue not found")
    with capture_logs():
        assert tracer.add_to_review_queue("t2") is False
    api.add_error = None
    assert tracer.add_to_review_queue("t2") is True
    assert api.queue_lists == 4


def _item(trace: str, minutes: int, kind: str = "TRACE", status: str = "PENDING") -> Any:
    return SimpleNamespace(
        object_id=trace,
        object_type=kind,
        status=status,
        created_at=NOW + timedelta(minutes=minutes),
    )


def test_queued_traces_reads_back_to_the_given_time() -> None:
    api = FakeApi()
    api.item_pages = [  # newest first, as Langfuse lists them
        [_item("t4", 4), _item("s", 3, "SESSION"), _item("reviewed", 3, status="COMPLETED")],
        [_item("t2", 2), _item("t0", -1)],
        [_item("t-old", -2)],
    ]
    assert _with_api(api).queued_traces(NOW) == {"t4", "t2", "t0"}
    assert api.item_calls == 2


def _score(sid: str, value: Any, minutes: int = 0, **kw: Any) -> Any:
    at = NOW + timedelta(minutes=minutes)
    return SimpleNamespace(
        id=sid,
        name=kw.get("name", "review_decision"),
        value=value,
        timestamp=at,
        updated_at=at + timedelta(seconds=9),
        source=kw.get("source", "API"),
        data_type=kw.get("data_type", "CATEGORICAL"),
        comment=kw.get("comment"),
        author_user_id=kw.get("author"),
        subject=kw.get("subject", SimpleNamespace(kind="trace", id=f"trace-{sid}")),
    )


def _page(*scores: Any, cursor: str | None = None) -> Any:
    return SimpleNamespace(data=list(scores), meta=SimpleNamespace(cursor=cursor))


def test_review_decisions_reads_every_page_and_judges_nothing() -> None:
    api = FakeApi()
    session = SimpleNamespace(kind="session", id="s")
    observation = SimpleNamespace(kind="observation", id="ob", trace_id="trace-o")
    api.score_pages = [
        _page(_score("b", "reject", 2, author="u1", comment="no"), _score("x", 1.0), cursor="n"),
        _page(_score("s", "approve", subject=session), _score("o", "rerun", subject=observation)),
    ]
    found = _with_api(api).review_decisions(["t1", "t2"])
    assert found is not None
    assert [(s.score_id, s.trace_id, s.value) for s in found] == [
        ("b", "trace-b", "reject"),
        ("x", "trace-x", "1.0"),
        ("s", "", "approve"),
        ("o", "trace-o", "rerun"),
    ]
    assert (found[0].author, found[0].comment, found[0].name) == ("u1", "no", "review_decision")
    assert [c["cursor"] for c in api.score_calls] == [None, "n"]
    for call in api.score_calls:
        assert (call["name"], call["trace_id"]) == ("review_decision", "t1,t2")
        assert call["from_timestamp"] is None  # no clock can hide a decision


def test_a_score_says_who_made_it_and_what_it_is_on() -> None:
    api = FakeApi()
    session = SimpleNamespace(kind="session", id="s")
    api.score_pages = [
        _page(
            _score("a", "approve", source=ScoreSource.ANNOTATION),
            _score("b", "approve", source=ScoreSource.API, data_type="TEXT", subject=session),
            _score("c", "approve", subject=None),
        )
    ]
    found = _with_api(api).review_decisions(["t"]) or []
    assert [(s.source, s.data_type, s.subject) for s in found] == [
        ("ANNOTATION", "CATEGORICAL", "trace"),
        ("API", "TEXT", "session"),
        ("API", "CATEGORICAL", ""),
    ]
    assert found[0].updated_at == NOW + timedelta(seconds=9)


def test_a_read_that_breaks_half_way_gives_nothing() -> None:
    """Half the scores could miss the newest decision, so they must not be used."""
    api = FakeApi()
    api.score_pages = [_page(_score("a", "approve"), cursor="n")]  # page two raises
    with capture_logs() as logs:
        assert _with_api(api).review_decisions(["t"]) is None
    assert [e["op"] for e in logs] == ["review_decisions"]


def test_review_decisions_since_is_limited_in_pages() -> None:
    api = FakeApi()
    api.score_pages = [_page(_score(str(n), "approve"), cursor="n") for n in range(50)]
    found = _with_api(api).review_decisions_since(NOW)
    assert len(found) == len(api.score_calls) == langfuse_tracer.SINCE_PAGES
    assert api.score_calls[0]["from_timestamp"] == NOW
    assert api.score_calls[0]["trace_id"] is None


@pytest.mark.parametrize(
    ("value", "sent", "data_type"),
    [(True, True, "BOOLEAN"), ("unverifiable", "unverifiable", "CATEGORICAL"), (4, 4, "NUMERIC")],
)
def test_score_types(value: Any, sent: Any, data_type: str) -> None:
    calls: list[dict[str, Any]] = []
    client: Any = SimpleNamespace(create_score=lambda **kw: calls.append(kw))
    LangfuseTracer(client, review_queue="q").score(trace_id="t", name="n", value=value, comment="c")
    assert calls == [
        {
            "trace_id": "t",
            "name": "n",
            "value": sent,
            "data_type": data_type,
            "comment": "c",
        }
    ]


def test_a_failed_experiment_link_keeps_the_trace(
    rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = propagation._propagate_attributes

    def changed(**kw: Any) -> Any:
        if "experiment" in kw:  # the SDK's public propagate_attributes uses it too
            raise TypeError("the private helper has changed")
        return real(**kw)

    monkeypatch.setattr(propagation, "_propagate_attributes", changed)
    with capture_logs() as logs, _eval_trace(rec.tracer, Experiment("e", "n", None, {})) as trace:
        assert trace.trace_id is not None
        trace.generation("judge", model="m", prompt="p").fail("e", "E")
        trace.finish("evaluated")
    assert [(e["event"], e["op"]) for e in logs] == [("langfuse_unavailable", "experiment_link")]
    root = rec.one("eval-case")
    assert meta(root, "outcome") == "evaluated"
    judge = rec.one("judge")
    assert judge.parent is not None and judge.parent.span_id == root.context.span_id
    assert attr(root, "langfuse.experiment.id") is None
    assert attr(root, "langfuse.environment") != "sdk-experiment"
