"""The ``llm_calls`` table: one row per model call, failed ones included.

Postgres is the record of every call (tokens, cost, latency, errors). Langfuse only shows them.
"""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import Connection, insert, update

from pdfsum.db.schema import documents, llm_calls
from pdfsum.llm.base import Usage
from pdfsum.llm.costs import Prices, cost_usd
from pdfsum.summarise.summariser import CallRecord

_OK = "ok"
_FAILED = "error"


def record_calls(
    conn: Connection,
    doc_id: UUID,
    calls: list[CallRecord],
    prompt_version: str,
    prices: Prices,
) -> tuple[int, int, Decimal]:
    """Insert one row per call, add the totals to the document, and return them.

    Returns the input tokens, the output tokens and the cost in USD of these calls. A failed
    call the model answered (``SchemaError``) was paid for and counts; one with no answer has no
    usage and adds nothing. The totals are added, not set: a document tried again keeps the
    spend of its earlier attempts.
    """
    rows = []
    tokens_in = tokens_out = 0
    cost = Decimal("0")
    for call in calls:
        usage = Usage(0, 0, 0)
        call_cost = Decimal("0")
        model = call.model
        latency_ms: int | None = None
        request_id: str | None = None
        used = call.result.call if call.result is not None else call.failed_call
        if used is not None:
            usage, model = used.usage, used.model
            latency_ms, request_id = used.latency_ms, used.request_id
            call_cost = cost_usd(model, usage, prices, provider=used.provider)
        tokens_in += usage.input_tokens
        tokens_out += usage.output_tokens
        cost += call_cost
        first, last = call.page_range or (None, None)
        rows.append(
            {
                "document_id": doc_id,
                "kind": call.kind,
                "section_index": call.section_index,
                "page_range": None if first is None else f"{first}-{last}",
                "model": model,
                "prompt_version": prompt_version,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cost_usd": call_cost,
                "latency_ms": latency_ms,
                "outcome": _OK if call.error is None else (call.error_type or _FAILED),
                "error": call.error,
                "provider_request_id": request_id,
                "langfuse_trace_id": call.trace_id,
                "langfuse_observation_id": call.observation_id,
            }
        )
    if rows:
        conn.execute(insert(llm_calls), rows)
        conn.execute(
            update(documents)
            .where(documents.c.id == doc_id)
            .values(
                total_input_tokens=documents.c.total_input_tokens + tokens_in,
                total_output_tokens=documents.c.total_output_tokens + tokens_out,
                total_cost_usd=documents.c.total_cost_usd + cost,
            )
        )
    return tokens_in, tokens_out, cost
