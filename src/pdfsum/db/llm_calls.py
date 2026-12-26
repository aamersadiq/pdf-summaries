"""The ``llm_calls`` table: one row per model call, failed ones included.

Postgres is the record of every call (tokens, cost, latency, errors). Langfuse only shows them.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, insert, select, update
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

from pdfsum.db.schema import documents, llm_calls
from pdfsum.llm.base import Usage
from pdfsum.llm.costs import Prices, cost_usd
from pdfsum.summarise.summariser import CallRecord

_OK = "ok"
_FAILED = "error"


class Spend(NamedTuple):
    """What a set of calls used."""

    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


def call_row(call: CallRecord, prompt_version: str, prices: Prices) -> dict[str, Any]:
    """One call as ``llm_calls`` columns, without whose call it was.

    A failed call the model answered (``SchemaError``) was paid for and has its usage and cost;
    one with no answer has none.
    """
    usage = Usage(0, 0, 0)
    cost = Decimal("0")
    model = call.model
    latency_ms: int | None = None
    request_id: str | None = None
    used = call.result.call if call.result is not None else call.failed_call
    if used is not None:
        usage, model = used.usage, used.model
        latency_ms, request_id = used.latency_ms, used.request_id
        cost = cost_usd(model, usage, prices, provider=used.provider)
    first, last = call.page_range or (None, None)
    return {
        "id": call.row_id or uuid4(),
        "kind": call.kind,
        "section_index": call.section_index,
        "page_range": None if first is None else f"{first}-{last}",
        "model": model,
        "prompt_version": prompt_version,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cost_usd": cost,
        "latency_ms": latency_ms,
        "outcome": _OK if call.error is None else (call.error_type or _FAILED),
        "error": call.error,
        "provider_request_id": request_id,
        "langfuse_trace_id": call.trace_id,
        "langfuse_observation_id": call.observation_id,
    }


def spend(rows: Sequence[Mapping[str, Any]]) -> Spend:
    return Spend(
        sum(row["input_tokens"] for row in rows),
        sum(row["output_tokens"] for row in rows),
        sum((row["cost_usd"] for row in rows), Decimal("0")),
    )


def unrecorded(calls: Sequence[CallRecord], prices: Prices) -> dict[str, Any]:
    """What calls without ``llm_calls`` rows used, as fields of the ``llm_calls_not_recorded`` log
    line, so that the spend can still be found."""
    lost = spend([call_row(call, "", prices) for call in calls])
    return {
        "calls": len(calls),
        "input_tokens": lost.input_tokens,
        "output_tokens": lost.output_tokens,
        "cost_usd": str(lost.cost_usd),
    }


def is_recorded(conn: Connection, call: CallRecord) -> bool:
    """Whether this very call (by its ``row_id``) has its row."""
    if call.row_id is None:
        return False
    found = conn.execute(select(llm_calls.c.id).where(llm_calls.c.id == call.row_id)).first()
    return found is not None


def record_calls(
    conn: Connection,
    doc_id: UUID,
    calls: list[CallRecord],
    prompt_version: str,
    prices: Prices,
) -> tuple[int, int, Decimal]:
    """Insert one row per call, add the totals to the document, and return them.

    Returns the input tokens, the output tokens and the cost in USD of these calls. The totals
    are added, not set: a document tried again keeps the spend of its earlier attempts.
    """
    rows = [{"document_id": doc_id, **call_row(call, prompt_version, prices)} for call in calls]
    total = spend(rows)
    if rows:
        conn.execute(insert(llm_calls), rows)
        conn.execute(
            update(documents)
            .where(documents.c.id == doc_id)
            .values(
                total_input_tokens=documents.c.total_input_tokens + total.input_tokens,
                total_output_tokens=documents.c.total_output_tokens + total.output_tokens,
                total_cost_usd=documents.c.total_cost_usd + total.cost_usd,
            )
        )
    return total


def record_case_calls(
    conn: Connection,
    test_case_id: str,
    calls: list[CallRecord],
    prompt_version: str,
    prices: Prices,
    *,
    eval_run_id: UUID | None = None,
) -> None:
    """Insert one row per call made for a case of the test set (there is no document)."""
    rows = [
        {
            "test_case_id": test_case_id,
            "eval_run_id": eval_run_id,
            **call_row(call, prompt_version, prices),
        }
        for call in calls
    ]
    if rows:
        conn.execute(insert(llm_calls), rows)


def database_problem(engine: Engine) -> str | None:
    """Why calls could not be recorded, in plain words; None when they can.

    Asked before a paid call. The words never hold the error's text, which may name secrets.
    """
    try:
        with engine.connect() as conn:
            conn.execute(select(llm_calls.c.test_case_id, llm_calls.c.eval_run_id).limit(0))
    except ProgrammingError:
        return "The database is not migrated. Run `docker compose run --rm migrate`."
    except SQLAlchemyError as exc:
        return (
            f"The database cannot be reached ({type(exc).__name__}). Check DATABASE_URL; with "
            "Compose, run `docker compose up -d --wait postgres`."
        )
    return None
