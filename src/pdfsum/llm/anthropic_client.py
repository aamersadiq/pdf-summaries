"""The Claude adapter.

The PDF goes in as a native ``document`` block before the text prompt. The answer is
structured output (``output_config.format``), so the model returns JSON that fits the schema.
We validate the text ourselves (not ``messages.parse``) so ``stop_reason`` is checked first
and a bad answer keeps its raw text.
The SDK's own retries are off: tenacity here is the only retry layer.
"""

import base64
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

import anthropic
import httpx2
import structlog
from anthropic.types import MessageParam, OutputConfigParam
from pydantic import ValidationError
from tenacity import (
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)
from tenacity.wait import wait_base

from pdfsum.config import Settings
from pdfsum.llm import deadline
from pdfsum.llm.answers import parse_answer
from pdfsum.llm.base import (
    CallKind,
    CallMeta,
    CallStopped,
    LLMResult,
    LLMTimeoutError,
    PdfInput,
    PermanentLLMError,
    ProviderBusy,
    SchemaError,
    T,
    TransientLLMError,
    Usage,
)
from pdfsum.llm.errors import http_error, is_about_billing, safe_message
from pdfsum.pdf.tools import extract_pages

log = structlog.get_logger(__name__)

_TRIES = 3


def _is_retryable(exc: BaseException) -> bool:
    # A timeout can take as long as LLM_TIMEOUT_SECONDS, so it is not retried here.
    # After a stop there is no time for another try.
    return isinstance(exc, TransientLLMError) and not isinstance(exc, LLMTimeoutError | CallStopped)


_TOKEN_HEADROOM = 0.8  # use at most 80% of the context window
_SIZE_WORDS = ("too large", "too long", "too big", "exceed", "request size")


class AnthropicClient:
    provider = "anthropic"

    def __init__(
        self, settings: Settings, *, sdk_client: anthropic.Anthropic | None = None
    ) -> None:
        self._settings = settings
        self._secret = settings.anthropic_api_key.get_secret_value()  # never in a message
        self.max_pages = settings.max_pages_per_request
        self.max_concurrency = settings.max_concurrency
        self._client = sdk_client or anthropic.Anthropic(
            api_key=settings.anthropic_api_key.get_secret_value(),
            # Per connect/read/write. The total limit per call is ``deadline.CallDeadline``.
            timeout=httpx2.Timeout(
                settings.llm_timeout_seconds,
                connect=min(settings.llm_timeout_seconds, deadline.CONNECT_TIMEOUT_SECONDS),
            ),
            max_retries=0,
            http_client=anthropic.DefaultHttpxClient(
                limits=httpx2.Limits(max_keepalive_connections=0),
                event_hooks={"request": [deadline.attach]},
            ),
        )
        self._wait: wait_base = wait_exponential_jitter(initial=1, max=30)

    # -- public ---------------------------------------------------------------------

    def generate(
        self,
        *,
        kind: CallKind,
        prompt: str,
        schema: type[T],
        model: str,
        pdf: PdfInput | None = None,
    ) -> LLMResult[T]:
        messages = self._messages(prompt, pdf)
        output_config = cast(
            OutputConfigParam,
            {"format": {"type": "json_schema", "schema": anthropic.transform_schema(schema)}},
        )
        started = time.monotonic()
        response = self._with_retries(
            lambda: self._client.messages.create(
                model=model,
                max_tokens=self._settings.llm_max_output_tokens,
                messages=messages,
                output_config=output_config,
            )
        )
        latency_ms = int((time.monotonic() - started) * 1000)
        raw = "".join(b.text for b in response.content if b.type == "text")
        usage = Usage(
            response.usage.input_tokens,
            response.usage.output_tokens,
            response.usage.cache_read_input_tokens or 0,
        )
        call = CallMeta(
            usage, model, self.provider, latency_ms, getattr(response, "_request_id", None)
        )
        if response.stop_reason == "refusal":  # answered, so paid for
            raise PermanentLLMError("refusal", call=call)
        if response.stop_reason == "max_tokens":
            raise SchemaError(raw, "the answer was cut off at the output token limit", call=call)
        try:
            parsed = parse_answer(raw, schema)
        except ValidationError as exc:
            raise SchemaError(raw, str(exc), call=call) from exc
        return LLMResult(
            parsed=parsed,
            raw=raw,
            usage=call.usage,
            latency_ms=call.latency_ms,
            model=call.model,
            provider=call.provider,
            request_id=call.request_id,
        )

    def fits_single_request(self, pdf_path: Path, n_pages: int) -> bool:
        if n_pages > self._settings.max_pages_per_request:
            return False
        pdf = PdfInput(pdf_path, 1, n_pages)
        try:
            counted = self._with_retries(
                lambda: self._client.messages.count_tokens(
                    model=self._settings.summary_model,
                    messages=self._messages("Summarise.", pdf),
                )
            )
        except PermanentLLMError as exc:
            if exc.reason == "too_large":  # too large even to count, so it does not fit
                return False
            raise
        return counted.input_tokens < _TOKEN_HEADROOM * self._settings.summary_context_tokens

    # -- internals ------------------------------------------------------------------

    @classmethod
    def _messages(cls, prompt: str, pdf: PdfInput | None) -> list[MessageParam]:
        return [cast(MessageParam, {"role": "user", "content": cls._content(prompt, pdf)})]

    @staticmethod
    def _content(prompt: str, pdf: PdfInput | None) -> list[dict[str, object]]:
        blocks: list[dict[str, object]] = []
        if pdf is not None:
            data = base64.standard_b64encode(extract_pages(pdf.path, pdf.first_page, pdf.last_page))
            blocks.append(
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": data.decode("ascii"),
                    },
                }
            )
        blocks.append({"type": "text", "text": prompt})
        return blocks

    def _with_retries[R](self, call: Callable[[], R]) -> R:
        with deadline.CallDeadline(self._settings.llm_timeout_seconds) as limit:

            def attempt() -> R:
                try:
                    return limit.run(call)
                except anthropic.APIError as exc:
                    raise _map_error(exc, self._secret) from exc

            retrying = Retrying(
                retry=retry_if_exception(_is_retryable),
                stop=stop_after_attempt(_TRIES),
                wait=self._wait,
                sleep=limit.sleep,
                reraise=True,
                before_sleep=lambda s: log.warning("llm_retry", attempt=s.attempt_number),
            )
            return retrying(attempt)


def _map_error(exc: anthropic.APIError, secret: str) -> Exception:
    message = safe_message(_own_words(exc), secret)
    if isinstance(exc, anthropic.APITimeoutError):
        if isinstance(exc.__cause__, httpx2.ConnectTimeout):  # nobody there: not a slow document
            return ProviderBusy(f"connection: {message}")
        return LLMTimeoutError(f"timeout: {message}")
    if isinstance(exc, anthropic.APIConnectionError):
        return ProviderBusy(f"connection: {message}")
    if isinstance(exc, anthropic.APIStatusError):
        status = exc.status_code
        about_size = any(word in message.lower() for word in _SIZE_WORDS)
        if status == 413 or (status == 400 and about_size and not is_about_billing(400, message)):
            return PermanentLLMError("too_large")
        return http_error(status, message)
    return PermanentLLMError(f"api_error: {message}")


def _own_words(exc: anthropic.APIError) -> str:
    """The message inside the answer, without the JSON round it."""
    error = exc.body.get("error") if isinstance(exc.body, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return message if isinstance(message, str) and message else exc.message
