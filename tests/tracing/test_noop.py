from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from structlog.testing import capture_logs
from tests.tracing.helpers import result

from pdfsum.config import Settings
from pdfsum.tracing.langfuse_tracer import make_tracer
from pdfsum.tracing.tracer import NoopTracer, Tracer


def test_noop_tracer_accepts_all_calls() -> None:
    tracer: Tracer = NoopTracer()
    with tracer.document_trace(
        document_id=uuid4(),
        asx_id="02791234",
        attempt=1,
        provider="ollama",
        model="m",
        prompt_version="v1",
        page_count=2,
        sha256="a" * 64,
    ) as trace:
        assert trace.trace_id is None
        with trace.span("summarise", path="single") as span:
            generation = span.generation("single", model="m", prompt="p", pages=(1, 2))
            assert (generation.trace_id, generation.observation_id) == (None, None)
            generation.succeed(result(), Decimal("0"))
            span.generation("single", model="m", prompt="p").fail("bad", "SchemaError", "raw")
            span.update(a=1)
            span.error("x")
        trace.attach_pdf(Path("x.pdf"))
        trace.finish("published", output={"a": 1})
    with tracer.judge_trace(
        document_id=uuid4(),
        document_trace_id=None,
        asx_id="02791234",
        attempt=1,
        provider="ollama",
        model="m",
        prompt_version="v1",
        sha256="a" * 64,
    ) as judging:
        assert judging.trace_id is None
        judging.finish("graded", output={"faithfulness": 5})
    tracer.score(trace_id="t", name="format", value=True, comment="c")
    assert tracer.enabled is False
    assert tracer.add_to_review_queue("t") is False
    assert tracer.queued_traces(datetime.now(UTC)) is None
    assert tracer.review_decisions(["t"]) is None
    assert tracer.review_decisions_since(datetime.now(UTC)) == []
    tracer.flush()
    tracer.shutdown()


def test_noop_span_lets_exceptions_through() -> None:
    with (
        pytest.raises(ValueError, match="boom"),
        NoopTracer().document_trace(
            document_id=uuid4(),
            asx_id="1",
            attempt=1,
            provider="p",
            model="m",
            prompt_version="v1",
            sha256="a",
        ) as trace,
        trace.span("save"),
    ):
        raise ValueError("boom")


def test_make_tracer_is_noop_when_disabled() -> None:
    settings = Settings(
        _env_file=None,
        langfuse_enabled=False,
        langfuse_public_key="pk",
        langfuse_secret_key="sk",
    )
    with capture_logs() as logs:
        assert isinstance(make_tracer(settings), NoopTracer)
    assert logs == []


@pytest.mark.parametrize("keys", [("", ""), ("pk", ""), ("", "sk")])
def test_enabled_without_keys_warns_and_traces_nothing(keys: tuple[str, str]) -> None:
    settings = Settings(
        _env_file=None,
        langfuse_enabled=True,
        langfuse_public_key=keys[0],
        langfuse_secret_key=keys[1],
    )
    with capture_logs() as logs:
        assert isinstance(make_tracer(settings), NoopTracer)
    (entry,) = logs
    assert entry["event"] == "tracing_off" and entry["log_level"] == "warning"
