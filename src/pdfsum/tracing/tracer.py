"""What the worker tells a tracer, and the tracer that sends nothing.

The worker and the summariser only know these protocols. ``NoopTracer`` is used when tracing is
off and in tests; ``LangfuseTracer`` (``langfuse_tracer.py``) sends to Langfuse. No method here
may raise or wait on the network for long: a tracing fault must never touch a document.

Parents are explicit: a child is started from its parent's handle, never from a "current span".
So a section call made in the summariser's thread pool still lands under ``summarise``.
"""

from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol
from uuid import UUID

from pdfsum.llm.base import CallMeta, LLMResult

Outcome = Literal[
    "published",
    "held",
    "duplicate",
    "failed",
    "claim_lost",
    "graded",
    "summary_changed",
    "stopped",
    "evaluated",
]
"""How an attempt ended. ``failed`` and ``held`` also tag the trace. ``stopped``: the worker had
to stop first, so the document (or the judge's attempt) was given back; also a test case that an
eval run did not finish. ``graded`` and ``summary_changed`` (the grade was for an older summary)
are the online judge's. ``evaluated`` is a test case that was measured."""


class Experiment(NamedTuple):
    """One eval run as Langfuse shows it: a run on a dataset, with a trace per case."""

    id: str
    name: str
    dataset_id: str | None
    """None when nothing is traced, or when the dataset could not be found."""
    metadata: dict[str, str]


class ReviewScore(NamedTuple):
    """One score read back from Langfuse, as it is there: nothing in it has been checked."""

    score_id: str
    trace_id: str
    """Empty when the score is not on a trace or on a step of one."""
    name: str
    value: str
    author: str
    """The Langfuse user id of the reviewer; empty for a score sent through the API."""
    comment: str | None
    updated_at: datetime
    """When Langfuse last stored the score, by its own clock. An edit keeps the id and moves
    this, so the two together name one version of a score."""
    source: str
    """ANNOTATION: a person, in the web page. API or EVAL: a program."""
    data_type: str
    subject: str
    """What it is on: ``trace``, ``observation`` (one step), ``session`` ... or empty."""


class GenerationHandle(Protocol):
    """One model call in progress. End it once, with ``succeed`` or ``fail``."""

    @property
    def trace_id(self) -> str | None: ...

    @property
    def observation_id(self) -> str | None: ...

    def succeed(self, result: LLMResult[Any], cost_usd: Decimal) -> None: ...

    def fail(
        self,
        error: str,
        error_type: str,
        output: str | None = None,
        *,
        call: CallMeta | None = None,
        cost_usd: Decimal | None = None,
    ) -> None:
        """``call`` and ``cost_usd``: what a failed call used, if the model answered."""
        ...


class SpanHandle(Protocol):
    """One step in progress."""

    def span(self, name: str, **metadata: Any) -> AbstractContextManager["SpanHandle"]:
        """A child step, timed from entry to exit. An exception marks it and passes through."""
        ...

    def generation(
        self,
        name: str,
        *,
        model: str,
        prompt: str,
        pages: tuple[int, int] | None = None,
        **metadata: Any,
    ) -> GenerationHandle:
        """Start a model call now. Its latency is the time until ``succeed`` or ``fail``."""
        ...

    def update(self, **metadata: Any) -> None: ...

    def error(self, message: str) -> None:
        """Mark this step as failed."""
        ...


class TraceHandle(SpanHandle, Protocol):
    """One processing attempt."""

    @property
    def trace_id(self) -> str | None:
        """None when nothing is being traced."""
        ...

    def attach_pdf(self, path: Path) -> None:
        """Tell the reader where the source PDF is. The last call wins."""
        ...

    def finish(self, outcome: Outcome, *, error: str | None = None, output: Any = None) -> None:
        """Record how the attempt ended. The trace itself ends when its context exits."""
        ...


class Tracer(Protocol):
    @property
    def enabled(self) -> bool:
        """False when there is no Langfuse to send to or read from."""
        ...

    def document_trace(
        self,
        *,
        document_id: UUID,
        asx_id: str,
        attempt: int,
        provider: str,
        model: str,
        prompt_version: str,
        sha256: str,
        original_name: str = "",
        page_count: int | None = None,
    ) -> AbstractContextManager[TraceHandle]:
        """One trace for one attempt (session = ``document_id``). ``page_count`` is usually not
        known yet; add it later with ``update(page_count=...)``."""
        ...

    def judge_trace(
        self,
        *,
        document_id: UUID,
        document_trace_id: str | None,
        asx_id: str,
        attempt: int,
        provider: str,
        model: str,
        prompt_version: str,
        sha256: str,
        original_name: str = "",
    ) -> AbstractContextManager[TraceHandle]:
        """One trace for one attempt to grade a summary, in the document's session.
        ``model`` and ``prompt_version`` are the judge's."""
        ...

    def experiment(
        self, *, dataset: str, experiment_id: str, name: str, metadata: dict[str, str]
    ) -> Experiment:
        """Describe an eval run for ``eval_case_trace``. Waits a few seconds at most."""
        ...

    def eval_case_trace(
        self,
        *,
        experiment: Experiment,
        case_id: str,
        item_id: str,
        item_input: dict[str, Any],
        expected_output: Any,
        reviewed: bool,
        provider: str,
        model: str,
        prompt_version: str,
        sha256: str,
    ) -> AbstractContextManager[TraceHandle]:
        """One trace for one test case, linked to its dataset item and the experiment."""
        ...

    def score_experiment(
        self, experiment: Experiment, *, name: str, value: bool, comment: str | None = None
    ) -> None:
        """Send a score of the whole eval run in the background."""
        ...

    def score(
        self,
        *,
        trace_id: str,
        name: str,
        value: float | str | bool,
        comment: str | None = None,
    ) -> None:
        """Send a score in the background."""
        ...

    def add_to_review_queue(self, trace_id: str) -> bool:
        """True once Langfuse has confirmed it. After False the item may still be there (its
        answer was lost), and Langfuse accepts doubles: ask ``queued_traces`` before a retry."""
        ...

    def queued_traces(self, since: datetime) -> set[str] | None:
        """Traces put in the review queue at or after ``since``, reviewed ones too.
        None when they could not all be read."""
        ...

    def review_decisions(self, trace_ids: Sequence[str]) -> list[ReviewScore] | None:
        """Every ``review_decision`` score on these traces, in no particular order.
        None when they could not all be read, because one that matters might be missing."""
        ...

    def review_decisions_since(self, since: datetime) -> list[ReviewScore]:
        """``review_decision`` scores on any trace from ``since`` on, for information only: at
        most a few pages, and empty when Langfuse could not be read."""
        ...

    def flush(self) -> None:
        """Send anything still buffered, within a few seconds. Never raises."""
        ...

    def shutdown(self) -> None:
        """Flush and stop, within a few seconds. Never raises."""
        ...


class NoopHandle:
    """A trace, span and generation that go nowhere."""

    trace_id: str | None = None
    observation_id: str | None = None

    def span(self, name: str, **metadata: Any) -> AbstractContextManager[SpanHandle]:
        return nullcontext(self)

    def generation(
        self,
        name: str,
        *,
        model: str,
        prompt: str,
        pages: tuple[int, int] | None = None,
        **metadata: Any,
    ) -> GenerationHandle:
        return self

    def update(self, **metadata: Any) -> None:
        return None

    def error(self, message: str) -> None:
        return None

    def succeed(self, result: LLMResult[Any], cost_usd: Decimal) -> None:
        return None

    def fail(
        self,
        error: str,
        error_type: str,
        output: str | None = None,
        *,
        call: CallMeta | None = None,
        cost_usd: Decimal | None = None,
    ) -> None:
        return None

    def attach_pdf(self, path: Path) -> None:
        return None

    def finish(self, outcome: Outcome, *, error: str | None = None, output: Any = None) -> None:
        return None


NOOP_HANDLE = NoopHandle()


class NoopTracer:
    """Sends nothing."""

    enabled: bool = False

    def document_trace(
        self,
        *,
        document_id: UUID,
        asx_id: str,
        attempt: int,
        provider: str,
        model: str,
        prompt_version: str,
        sha256: str,
        original_name: str = "",
        page_count: int | None = None,
    ) -> AbstractContextManager[TraceHandle]:
        return nullcontext(NOOP_HANDLE)

    def judge_trace(
        self,
        *,
        document_id: UUID,
        document_trace_id: str | None,
        asx_id: str,
        attempt: int,
        provider: str,
        model: str,
        prompt_version: str,
        sha256: str,
        original_name: str = "",
    ) -> AbstractContextManager[TraceHandle]:
        return nullcontext(NOOP_HANDLE)

    def experiment(
        self, *, dataset: str, experiment_id: str, name: str, metadata: dict[str, str]
    ) -> Experiment:
        return Experiment(experiment_id, name, None, metadata)

    def eval_case_trace(
        self,
        *,
        experiment: Experiment,
        case_id: str,
        item_id: str,
        item_input: dict[str, Any],
        expected_output: Any,
        reviewed: bool,
        provider: str,
        model: str,
        prompt_version: str,
        sha256: str,
    ) -> AbstractContextManager[TraceHandle]:
        return nullcontext(NOOP_HANDLE)

    def score_experiment(
        self, experiment: Experiment, *, name: str, value: bool, comment: str | None = None
    ) -> None:
        return None

    def score(
        self,
        *,
        trace_id: str,
        name: str,
        value: float | str | bool,
        comment: str | None = None,
    ) -> None:
        return None

    def add_to_review_queue(self, trace_id: str) -> bool:
        return False

    def queued_traces(self, since: datetime) -> set[str] | None:
        return None

    def review_decisions(self, trace_ids: Sequence[str]) -> list[ReviewScore] | None:
        return None

    def review_decisions_since(self, since: datetime) -> list[ReviewScore]:
        return []

    def flush(self) -> None:
        return None

    def shutdown(self) -> None:
        return None
