"""One traced call to the judge model, for the worker's online judge and for the eval run.

It is made once: whether to ask again, and what a failure means, is up to the caller.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from pdfsum.llm.base import CallStopped, LLMResult, PermanentLLMError, SchemaError
from pdfsum.llm.costs import Prices, cost_usd
from pdfsum.summarise.summariser import CallRecord
from pdfsum.tracing.tracer import GenerationHandle, SpanHandle


@dataclass(frozen=True)
class JudgeCall[R: BaseModel]:
    """How the call ended: a ``result`` or an ``error``, never both."""

    result: LLMResult[R] | None
    error: Exception | None
    record: CallRecord | None
    """For ``llm_calls``. None if the model was never called."""


def shorten(text: str, limit: int) -> str:
    """One line of a readable length."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 3] + "..."


def call_judge[R: BaseModel](
    ask: Callable[[Callable[[str], None]], LLMResult[R]],
    trace: SpanHandle,
    name: str,
    *,
    model: str,
    pages: tuple[int, int] | None,
    prices: Prices,
    allow: Callable[[], None] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> JudgeCall[R]:
    """Run ``ask`` (one of the two judges, given its ``before_call``) as a generation of ``trace``.

    ``allow`` is called right before the model is; if it raises, no call is made. Ordinary errors
    come back in the answer. An interrupt is raised, and the call it cut off has no record.
    """
    started: list[GenerationHandle] = []

    def before_call(prompt: str) -> None:
        if allow is not None:
            allow()
        started.append(
            trace.generation(
                name, model=model, prompt=prompt, pages=pages, kind="judge", **(metadata or {})
            )
        )

    def record(**ended: Any) -> CallRecord:
        return CallRecord(
            "judge",
            None,
            pages,
            None,
            None,
            model=model,
            trace_id=started[0].trace_id,
            observation_id=started[0].observation_id,
        )._replace(**ended)

    try:
        result = ask(before_call)
    except Exception as exc:
        if not started:
            return JudgeCall(None, exc, None)
        used = exc.call if isinstance(exc, SchemaError | PermanentLLMError) else None
        error_type = type(exc).__name__
        started[0].fail(
            str(exc),
            error_type,
            output=exc.raw if isinstance(exc, SchemaError) else None,
            call=used,
            cost_usd=None
            if used is None
            else cost_usd(used.model, used.usage, prices, provider=used.provider),
        )
        if isinstance(exc, CallStopped) and not exc.tried:
            return JudgeCall(None, exc, None)
        return JudgeCall(None, exc, record(error=str(exc), error_type=error_type, failed_call=used))
    except BaseException as exc:
        if started:
            started[0].fail(str(exc), type(exc).__name__, call=None, cost_usd=None)
        raise
    started[0].succeed(
        result, cost_usd(result.model, result.usage, prices, provider=result.provider)
    )
    return JudgeCall(result, None, record(result=result))
