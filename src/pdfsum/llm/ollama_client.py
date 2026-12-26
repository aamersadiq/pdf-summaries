"""The Ollama adapter (local development).

Ollama models cannot read a PDF, so each page goes in as an image, plus the page's text.
"""

import time
from collections.abc import Callable
from pathlib import Path

import httpx
import ollama
import structlog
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
from pdfsum.llm.errors import http_error, safe_message
from pdfsum.pdf.tools import page_texts, render_pages_png

log = structlog.get_logger(__name__)

_TRIES = 3


def _is_retryable(exc: BaseException) -> bool:
    # A timeout can take as long as LLM_TIMEOUT_SECONDS, so it is not retried here.
    # After a stop there is no time for another try.
    return isinstance(exc, TransientLLMError) and not isinstance(exc, LLMTimeoutError | CallStopped)


class OllamaClient:
    provider = "ollama"

    def __init__(self, settings: Settings, *, client: ollama.Client | None = None) -> None:
        self._settings = settings
        self.max_pages = settings.ollama_max_pages_per_request
        self.max_concurrency = settings.ollama_max_concurrency
        self._client = client or ollama.Client(
            host=settings.ollama_base_url,
            # Per connect/read/write. The total limit per call is ``deadline.CallDeadline``.
            timeout=httpx.Timeout(
                settings.llm_timeout_seconds,
                connect=min(settings.llm_timeout_seconds, deadline.CONNECT_TIMEOUT_SECONDS),
            ),
            limits=httpx.Limits(max_keepalive_connections=0),
            event_hooks={"request": [deadline.attach]},
        )
        self._wait: wait_base = wait_exponential_jitter(initial=1, max=30)

    def generate(
        self,
        *,
        kind: CallKind,
        prompt: str,
        schema: type[T],
        model: str,
        pdf: PdfInput | None = None,
    ) -> LLMResult[T]:
        message: dict[str, object] = {"role": "user", "content": prompt}
        if pdf is not None:
            texts = page_texts(pdf.path)[pdf.first_page - 1 : pdf.last_page]
            labelled = "\n\n".join(
                f"--- page {n} ---\n{text}" for n, text in enumerate(texts, start=pdf.first_page)
            )
            message["content"] = f"{prompt}\n\n{labelled}"
            message["images"] = render_pages_png(pdf.path, pdf.first_page, pdf.last_page)
        started = time.monotonic()
        response = self._with_retries(
            lambda: self._client.chat(
                model=model,
                messages=[message],
                format=schema.model_json_schema(),
                think=False,
                options={
                    "num_ctx": self._settings.ollama_num_ctx,
                    "num_predict": self._settings.llm_max_output_tokens,
                },
            )
        )
        latency_ms = int((time.monotonic() - started) * 1000)
        raw = response.message.content or ""
        prompt_tokens = response.prompt_eval_count or 0
        usage = Usage(prompt_tokens, response.eval_count or 0, 0)
        call = CallMeta(usage, model, self.provider, latency_ms)
        if prompt_tokens + self._settings.llm_max_output_tokens > self._settings.ollama_num_ctx:
            # The input may have been cut to fit the context window. It was answered all the same.
            raise PermanentLLMError("too_large", call=call)
        if response.done_reason == "length":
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
        return n_pages <= self._settings.ollama_max_pages_per_request

    def _with_retries[R](self, call: Callable[[], R]) -> R:
        with deadline.CallDeadline(self._settings.llm_timeout_seconds) as limit:

            def attempt() -> R:
                try:
                    return limit.run(call)
                except ollama.ResponseError as exc:
                    raise _map_response_error(exc) from exc
                except httpx.ConnectTimeout as exc:  # nobody there: not a slow document
                    raise ProviderBusy(f"connection: {safe_message(str(exc))}") from exc
                except (httpx.TimeoutException, TimeoutError) as exc:
                    raise LLMTimeoutError(f"timeout: {exc}") from exc
                except (httpx.TransportError, ConnectionError) as exc:
                    raise ProviderBusy(f"connection: {safe_message(str(exc))}") from exc

            retrying = Retrying(
                retry=retry_if_exception(_is_retryable),
                stop=stop_after_attempt(_TRIES),
                wait=self._wait,
                sleep=limit.sleep,
                reraise=True,
                before_sleep=lambda s: log.warning("llm_retry", attempt=s.attempt_number),
            )
            return retrying(attempt)


def _map_response_error(exc: ollama.ResponseError) -> Exception:
    """A model that was never pulled gives a 404: Ollama cannot be used until it is."""
    if exc.status_code == 413:
        return PermanentLLMError("too_large")
    return http_error(exc.status_code, safe_message(exc.error))
