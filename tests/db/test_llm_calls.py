"""``record_calls``: one ``llm_calls`` row per model call, and the totals on ``documents``."""

import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import Connection, insert, select

from pdfsum.config import Settings
from pdfsum.db.llm_calls import record_calls
from pdfsum.db.schema import documents, llm_calls
from pdfsum.llm.base import LLMResult, LLMTimeoutError, Usage
from pdfsum.llm.costs import load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.summarise.schema import Summary
from pdfsum.summarise.summariser import CallRecord, summarise_document

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
PRICES = load_prices(ROOT / "config" / "prices.yaml")


def _doc(conn: Connection) -> uuid.UUID:
    doc_id = uuid.uuid4()
    conn.execute(
        insert(documents).values(
            id=doc_id,
            asx_announcement_id=uuid.uuid4().hex[:8],
            original_name="a.pdf",
            file_path="input/a.pdf",
            content_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
            status="processing",
        )
    )
    return doc_id


def _result(model: str, provider: str, usage: Usage) -> LLMResult[Summary]:
    parsed = Summary(
        headline="h",
        announcement_type="other",
        key_points=["a", "b", "c"],
        key_figures=[],
        sections=[],
        is_scanned_or_unreadable=False,
    )
    return LLMResult(
        parsed=parsed,
        raw="{}",
        usage=usage,
        latency_ms=1200,
        model=model,
        provider=provider,
        request_id="req_1",
    )


def test_calls_recorded_with_cost(conn: Connection) -> None:
    doc_id = _doc(conn)
    calls = [
        CallRecord(
            "section",
            0,
            (1, 40),
            _result("claude-sonnet-5-5", "anthropic", Usage(1000, 200, 500)),
            None,
            trace_id="t1",
            observation_id="o1",
        ),
        CallRecord(
            "combine",
            None,
            None,
            _result("claude-sonnet-5-5", "anthropic", Usage(2000, 300, 0)),
            None,
        ),
    ]

    tokens_in, tokens_out, cost = record_calls(conn, doc_id, calls, "v1", PRICES)

    # (1000*2 + 200*10 + 500*0.1) / 1e6 = 0.004050 ; (2000*2 + 300*10) / 1e6 = 0.007
    assert (tokens_in, tokens_out) == (3000, 500)
    assert cost == Decimal("0.011050")
    rows = conn.execute(
        select(llm_calls).where(llm_calls.c.document_id == doc_id).order_by(llm_calls.c.created_at)
    ).all()
    assert [r.kind for r in rows] == ["section", "combine"]
    first = rows[0]
    assert (first.section_index, first.page_range) == (0, "1-40")
    assert (first.model, first.prompt_version) == ("claude-sonnet-5-5", "v1")
    assert (first.input_tokens, first.output_tokens, first.cache_read_tokens) == (1000, 200, 500)
    assert first.cost_usd == Decimal("0.004050")
    assert (first.latency_ms, first.outcome, first.error) == (1200, "ok", None)
    assert first.provider_request_id == "req_1"
    assert (first.langfuse_trace_id, first.langfuse_observation_id) == ("t1", "o1")
    assert (rows[1].langfuse_trace_id, rows[1].langfuse_observation_id) == (None, None)
    doc = conn.execute(select(documents).where(documents.c.id == doc_id)).one()
    assert (doc.total_input_tokens, doc.total_output_tokens) == (3000, 500)
    assert doc.total_cost_usd == Decimal("0.0111")


def test_totals_accumulate_over_attempts(conn: Connection) -> None:
    doc_id = _doc(conn)
    call = CallRecord("single", None, (1, 3), _result("m", "anthropic", Usage(10, 5, 0)), None)
    record_calls(conn, doc_id, [call], "v1", {})
    record_calls(conn, doc_id, [call], "v1", {})
    doc = conn.execute(select(documents).where(documents.c.id == doc_id)).one()
    assert (doc.total_input_tokens, doc.total_output_tokens) == (20, 10)


def test_ollama_call_costs_nothing(conn: Connection) -> None:
    doc_id = _doc(conn)
    result = _result("claude-sonnet-5-5", "ollama", Usage(1000, 1000, 0))
    _, _, cost = record_calls(
        conn, doc_id, [CallRecord("single", None, (1, 2), result, None)], "v1", PRICES
    )
    assert cost == Decimal("0")


def test_failed_call_recorded_with_error(conn: Connection) -> None:
    doc_id = _doc(conn)
    failed = CallRecord(
        "single", None, (1, 3), None, "the request timed out", "llm_timeout_error", "qwen"
    )

    tokens_in, tokens_out, cost = record_calls(conn, doc_id, [failed], "v1", PRICES)

    assert (tokens_in, tokens_out, cost) == (0, 0, Decimal("0"))
    row = conn.execute(select(llm_calls).where(llm_calls.c.document_id == doc_id)).one()
    assert row.error == "the request timed out"
    assert row.outcome == "llm_timeout_error"
    assert (row.model, row.input_tokens, row.latency_ms) == ("qwen", 0, None)
    assert row.cost_usd == Decimal("0")


def test_a_timed_out_call_can_be_told_from_one_that_cost_nothing(conn: Connection) -> None:
    """Its usage is not known. The row has zeros, and its outcome and error say why."""
    doc_id = _doc(conn)
    client = FakeLLMClient([LLMTimeoutError("timeout: the call ran past its 600 s limit")])
    settings = Settings(_env_file=None, prompts_dir=ROOT / "prompts")
    with pytest.raises(LLMTimeoutError) as info:
        summarise_document(Path("x.pdf"), 1, client, "claude-sonnet-5-5", settings)
    record_calls(conn, doc_id, info.value.calls, "v1", PRICES)

    row = conn.execute(select(llm_calls).where(llm_calls.c.document_id == doc_id)).one()
    assert row.outcome == "LLMTimeoutError" and row.error.startswith("timeout: ")
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == (0, 0, Decimal("0"))
