"""The LLM interface: the one seam between the pipeline and any model.

The Claude and Ollama adapters (Task 2.3) and the scripted fake (``fake.py``) all
implement ``LLMClient``. Errors are split so the worker knows what to do with them.
"""

from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)

CallKind = Literal["single", "section", "combine", "judge", "draft_facts"]


class LLMError(Exception):
    """Base of the errors the worker acts on.

    ``calls`` is set by ``summarise_document`` to the ``CallRecord`` list made before the
    error, so the worker can still write those calls to ``llm_calls``.
    """

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        self.calls: list[Any] = []


class TransientLLMError(LLMError):
    """A model call failed in a way that may succeed later (timeout, rate limit, 5xx).

    The worker counts the attempt and tries again on a later scan, up to ``MAX_ATTEMPTS``.
    """


class LLMTimeoutError(TransientLLMError):
    """The request timed out. Adapters do not retry it: the worker's attempt counter does."""


class ProviderBusy(TransientLLMError):
    """The provider did not take the call, and the adapter's own tries are used up: too many
    requests (429), its own trouble (5xx, 529), or no connection.

    The attempt counts, but the next document would get the same answer, so the worker waits.
    """


class CallStopped(TransientLLMError):
    """The call was cut, or never started, because the worker has to stop. Never retried here.

    The worker gives the document back: this was no failed attempt. ``tried`` is False if no
    request was started, so that nothing can have been paid for: then the call has no
    ``llm_calls`` row.
    """

    def __init__(self, message: str, *, tried: bool) -> None:
        super().__init__(message)
        self.tried = tried


class ProviderUnavailable(LLMError):
    """The provider cannot be used at all: a bad key, no credit, no permission or an unknown
    model. A person has to put it right.

    It says nothing about the document, so the attempt does not count. ``reason`` is ``http_401:``
    (or another status) with the provider's own message, on one short line and without secrets.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PermanentLLMError(LLMError):
    """A model call failed in a way that will not change on retry (bad request, refusal).

    The worker fails the document at once. The message is a short reason code that
    callers compare, for example ``"too_large"``. It is also available as ``.reason``;
    ``str(exc) == exc.reason``. ``call`` is what the call used, when the model did answer
    (a refusal, or an input over Ollama's context window); None when there was no answer.
    """

    def __init__(self, reason: str, *, call: "CallMeta | None" = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.call = call


class Usage(NamedTuple):
    """Token counts for one call."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int


class CallMeta(NamedTuple):
    """What one answered call used. It was paid for, whether or not the answer was usable."""

    usage: Usage
    model: str
    provider: str
    latency_ms: int
    request_id: str | None = None


class SchemaError(Exception):
    """The model answered, but not with JSON that fits the requested schema.

    ``raw`` is the model's text; ``error`` says what was wrong with it; ``call`` is what the
    call used (the adapters always set it).
    """

    def __init__(self, raw: str, error: str, *, call: CallMeta | None = None) -> None:
        super().__init__(error)
        self.raw = raw
        self.error = error
        self.call = call


class PdfInput(NamedTuple):
    """A page range (1-based, inclusive) of a PDF to send with the prompt."""

    path: Path
    first_page: int
    last_page: int


class LLMResult[R: BaseModel]:
    """What one model call returns."""

    def __init__(
        self,
        *,
        parsed: R,
        raw: str,
        usage: Usage,
        latency_ms: int,
        model: str,
        provider: str,
        request_id: str | None = None,
    ) -> None:
        self.parsed: R = parsed
        self.raw = raw
        self.usage = usage
        self.latency_ms = latency_ms
        self.model = model
        self.provider = provider
        self.request_id = request_id

    @property
    def call(self) -> CallMeta:
        """What this call used."""
        return CallMeta(self.usage, self.model, self.provider, self.latency_ms, self.request_id)


class LLMClient(Protocol):
    """One model provider. Raises ``TransientLLMError`` (``ProviderBusy``, ``LLMTimeoutError``),
    ``ProviderUnavailable``, ``PermanentLLMError`` and ``SchemaError``."""

    provider: str
    max_pages: int
    """The most pages one request may carry (a section is never bigger)."""
    max_concurrency: int
    """The most requests this provider should be sent at once."""

    def generate(
        self,
        *,
        kind: CallKind,
        prompt: str,
        schema: type[T],
        model: str,
        pdf: PdfInput | None = None,
    ) -> LLMResult[T]: ...

    def fits_single_request(self, pdf_path: Path, n_pages: int) -> bool:
        """True if the whole PDF can go in one request (page and size limits)."""
        ...
