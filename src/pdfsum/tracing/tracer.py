"""What the worker tells a tracer, and the tracer that sends nothing.

The worker and the summariser only know these protocols. ``NoopTracer`` is used when tracing is
off and in tests; ``LangfuseTracer`` (``langfuse_tracer.py``) sends to Langfuse. No method here
may raise or wait on the network for long: a tracing fault must never touch a document.

Parents are explicit: a child is started from its parent's handle, never from a "current span".
So a section call made in the summariser's thread pool still lands under ``summarise``.
"""

from contextlib import AbstractContextManager, nullcontext
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol
from uuid import UUID

from pdfsum.llm.base import LLMResult
from pdfsum.review.service import Decision

Outcome = Literal["published", "held", "duplicate", "failed", "claim_lost"]
"""How an attempt ended. ``failed`` and ``held`` also tag the trace."""


class ReviewScore(NamedTuple):
    """One reviewer decision (a ``review_decision`` score) read back from Langfuse."""

    score_id: str
    trace_id: str
    value: Decision
    author: str
    """The Langfuse user id of the reviewer; empty for a score sent through the API."""
    comment: str | None
    created_at: datetime


class GenerationHandle(Protocol):
    """One model call in progress. End it once, with ``succeed`` or ``fail``."""

    @property
    def trace_id(self) -> str | None: ...

    @property
    def observation_id(self) -> str | None: ...

    def succeed(self, result: LLMResult[Any], cost_usd: Decimal) -> None: ...

    def fail(self, error: str, error_type: str, output: str | None = None) -> None: ...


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

    def score(
        self, *, trace_id: str, name: str, value: float | str | bool, comment: str | None = None
    ) -> None: ...

    def add_to_review_queue(self, trace_id: str) -> None: ...

    def review_decisions_since(self, since: datetime) -> list[ReviewScore]:
        """Decisions with a score time at or after ``since``, oldest first.

        Empty also when Langfuse could not be read, so move ``since`` forward only to the time
        of a decision you received, never to "now".
        """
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

    def fail(self, error: str, error_type: str, output: str | None = None) -> None:
        return None

    def attach_pdf(self, path: Path) -> None:
        return None

    def finish(self, outcome: Outcome, *, error: str | None = None, output: Any = None) -> None:
        return None


NOOP_HANDLE = NoopHandle()


class NoopTracer:
    """Sends nothing."""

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

    def score(
        self, *, trace_id: str, name: str, value: float | str | bool, comment: str | None = None
    ) -> None:
        return None

    def add_to_review_queue(self, trace_id: str) -> None:
        return None

    def review_decisions_since(self, since: datetime) -> list[ReviewScore]:
        return []

    def flush(self) -> None:
        return None

    def shutdown(self) -> None:
        return None
