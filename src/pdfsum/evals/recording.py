"""What to say when the cost of a case's calls could not be written to the database."""

from collections.abc import Mapping, Sequence
from typing import Any

import structlog

from pdfsum.db.llm_calls import spend

log = structlog.get_logger(__name__)


def cost_not_recorded(case_id: str, rows: Sequence[Mapping[str, Any]], exc: Exception) -> str:
    """Log it and return it in words. Never the error's own text, which can hold data."""
    lost = spend(rows)
    log.error(
        "llm_calls_not_recorded",
        case_id=case_id,
        calls=len(rows),
        input_tokens=lost.input_tokens,
        output_tokens=lost.output_tokens,
        cost_usd=str(lost.cost_usd),
        error=type(exc).__name__,
    )
    return (
        f"COST NOT RECORDED: {len(rows)} call(s) for {case_id} could not be "
        f"written to llm_calls ({type(exc).__name__}): {lost.input_tokens} input "
        f"tokens, {lost.output_tokens} output tokens, US${lost.cost_usd}. "
        "No more calls are made"
    )
