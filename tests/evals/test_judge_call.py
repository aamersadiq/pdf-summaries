"""The one traced call to the judge that the worker and the eval run share."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from tests.evals import run_helpers as h

from pdfsum.evals.judge_call import call_judge
from pdfsum.llm.base import CallMeta, LLMTimeoutError, PermanentLLMError, Usage
from pdfsum.llm.costs import load_prices
from pdfsum.text import shorten
from pdfsum.tracing.tracer import NoopHandle

PRICES = load_prices(h.ROOT / "config" / "prices.yaml")
USED = CallMeta(Usage(1000, 0, 0), h.OPUS, "anthropic", 5, "req_no")


class Generation:
    trace_id = "a" * 32
    observation_id = "b" * 16

    def __init__(self) -> None:
        self.ended: list[tuple[Any, ...]] = []

    def succeed(self, result: Any, cost_usd: Decimal) -> None:
        self.ended.append(("ok", cost_usd))

    def fail(self, error: str, error_type: str, output: str | None = None, **kw: Any) -> None:
        self.ended.append((error_type, output, kw["call"], kw["cost_usd"]))


class Trace(NoopHandle):
    def __init__(self) -> None:
        self.generation_made = Generation()
        self.asked: list[dict[str, Any]] = []

    def generation(self, name: str, **kw: Any) -> Any:
        self.asked.append({"name": name, **kw})
        return self.generation_made


def _call(trace: Trace, outcome: Any, allow: Callable[[], None] | None = None) -> Any:
    def ask(before_call: Callable[[str], None]) -> Any:
        before_call("the prompt")
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return call_judge(
        ask,
        trace,
        "judge",
        model=h.OPUS,
        pages=(1, 2),
        prices=PRICES,
        allow=allow,
        metadata={"extra": 1},
    )


def test_an_answer_and_its_record() -> None:
    trace = Trace()
    answer = h.grade()
    done = _call(trace, answer)
    assert done.result is answer and done.error is None
    assert trace.asked == [
        {
            "name": "judge",
            "model": h.OPUS,
            "prompt": "the prompt",
            "pages": (1, 2),
            "kind": "judge",
            "extra": 1,
        }
    ]
    assert trace.generation_made.ended == [("ok", Decimal("0.004"))]
    assert (done.record.kind, done.record.page_range, done.record.result) == (
        "judge",
        (1, 2),
        answer,
    )
    assert (done.record.trace_id, done.record.observation_id) == ("a" * 32, "b" * 16)


@pytest.mark.parametrize(
    ("error", "used", "cost"),
    [
        (h.bad_answer(), h.bad_answer().call, Decimal("0.004")),
        (PermanentLLMError("refusal", call=USED), USED, Decimal("0.004")),
        (LLMTimeoutError("late"), None, None),
        (RuntimeError("?"), None, None),
    ],
)
def test_a_failed_call_keeps_what_it_used(error: Exception, used: Any, cost: Any) -> None:
    trace = Trace()
    done = _call(trace, error)
    assert done.result is None and done.error is error
    assert (done.record.error_type, done.record.failed_call) == (type(error).__name__, used)
    ((_, _, call, spent),) = trace.generation_made.ended
    assert (call, spent) == (used, cost)


def test_no_record_when_no_call_was_made() -> None:
    def refuse() -> None:
        raise ValueError("told to stop")

    trace = Trace()
    done = _call(trace, h.grade(), refuse)
    assert isinstance(done.error, ValueError) and done.record is None and trace.asked == []


def test_an_interrupt_ends_the_generation_and_is_raised() -> None:
    trace = Trace()
    with pytest.raises(KeyboardInterrupt):
        _call(trace, KeyboardInterrupt())
    assert [ended[0] for ended in trace.generation_made.ended] == ["KeyboardInterrupt"]


def test_shorten() -> None:
    assert shorten("a\n  b", 10) == "a b"
    assert shorten("x" * 20, 10) == "x" * 7 + "..."
