"""A real Langfuse client whose spans stay in memory, and shortcuts to read them."""

import json
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from langfuse import Langfuse
from langfuse.span_filter import is_langfuse_span
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from pdfsum.llm.base import LLMResult, Usage
from pdfsum.summarise.schema import Summary
from pdfsum.tracing.langfuse_tracer import LangfuseTracer

ROOT = Path(__file__).resolve().parents[2]
MODEL = "claude-sonnet-5-5"
SOURCE = "Revenue was $5m. Profit was $1m. No dividend."


@contextmanager
def hanging() -> Iterator[Callable[..., None]]:
    """An SDK call that does not answer. At the end it is let go and its threads are waited for,
    so that what they log does not land in the log another test is reading."""
    let_go = threading.Event()

    def call(*_a: Any, **_k: Any) -> None:
        let_go.wait(30)

    try:
        yield call
    finally:
        let_go.set()
        for thread in threading.enumerate():
            if thread.name.startswith("langfuse-"):
                thread.join(10)


def summary(points: list[str] | None = None) -> Summary:
    return Summary(
        headline="ABC half-year result",
        announcement_type="results",
        key_points=points or ["Revenue was $5m.", "Profit was $1m.", "No dividend."],
        key_figures=[],
        sections=[],
        is_scanned_or_unreadable=False,
    )


def result(points: list[str] | None = None) -> LLMResult[Summary]:
    parsed = summary(points)
    return LLMResult(
        parsed=parsed,
        raw=parsed.model_dump_json(),
        usage=Usage(1000, 200, 50),
        latency_ms=900,
        model=MODEL,
        provider="anthropic",
        request_id="req_1",
    )


class Recorder:
    """A ``LangfuseTracer`` over a real SDK client, with an in-memory exporter."""

    def __init__(self, wait_seconds: float = 4.0) -> None:
        self.exporter = InMemorySpanExporter()
        self.client = Langfuse(
            # The SDK keeps one client per public key, so each recorder needs its own.
            public_key=f"pk-test-{uuid.uuid4().hex}",
            secret_key="sk-test",
            base_url="http://127.0.0.1:9",
            tracer_provider=TracerProvider(shutdown_on_exit=False),
            span_exporter=self.exporter,
            should_export_span=is_langfuse_span,
        )
        # Scores would be sent to the closed port, with retries that make every flush slow.
        self.scores: list[dict[str, Any]] = []
        client: Any = self.client
        client.create_score = lambda **kw: self.scores.append(kw)
        self.tracer = LangfuseTracer(
            self.client, review_queue="Summary review", wait_seconds=wait_seconds
        )

    def spans(self) -> list[ReadableSpan]:
        self.client.flush()
        return list(self.exporter.get_finished_spans())

    def named(self, name: str) -> list[ReadableSpan]:
        return [s for s in self.spans() if s.name == name]

    def one(self, name: str) -> ReadableSpan:
        (span,) = self.named(name)
        return span


class Broken:
    """Every attribute is a call that raises, like an SDK that is wholly broken."""

    def __getattr__(self, name: str) -> Any:
        def boom(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError(f"langfuse is broken: {name}")

        return boom


def attr(span: ReadableSpan, key: str) -> Any:
    assert span.attributes is not None
    return span.attributes.get(key)


def meta(span: ReadableSpan, key: str) -> Any:
    raw = attr(span, f"langfuse.observation.metadata.{key}")
    return None if raw is None else json.loads(raw)


def tags(span: ReadableSpan) -> list[str]:
    return list(attr(span, "langfuse.trace.tags") or [])


def level(span: ReadableSpan) -> Any:
    return attr(span, "langfuse.observation.level")


def parent_name(spans: list[ReadableSpan], span: ReadableSpan) -> str | None:
    if span.parent is None:
        return None
    (found,) = [s.name for s in spans if s.context.span_id == span.parent.span_id]
    return found
