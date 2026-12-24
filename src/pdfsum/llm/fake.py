"""A scripted LLM client for unit tests. Never calls a model."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple, cast

from pydantic import BaseModel

from pdfsum.llm.base import CallKind, LLMResult, PdfInput, T, Usage


class RecordedCall(NamedTuple):
    kind: CallKind
    prompt: str
    schema: type[BaseModel]
    model: str
    pdf: PdfInput | None


class FakeLLMClient:
    """Returns the scripted items in order.

    A model is wrapped in an ``LLMResult`` with zero usage, a ready ``LLMResult`` is returned as-is,
    an exception is raised.
    """

    provider = "fake"

    def __init__(
        self,
        script: Sequence[BaseModel | LLMResult[Any] | Exception],
        max_pages: int = 100,
        max_concurrency: int = 4,
    ) -> None:
        self._script = list(script)
        self.max_pages = max_pages
        self.max_concurrency = max_concurrency
        self.calls: list[RecordedCall] = []

    def generate(
        self,
        *,
        kind: CallKind,
        prompt: str,
        schema: type[T],
        model: str,
        pdf: PdfInput | None = None,
    ) -> LLMResult[T]:
        self.calls.append(RecordedCall(kind, prompt, schema, model, pdf))
        assert self._script, "FakeLLMClient script is exhausted"
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, LLMResult):
            return cast(LLMResult[T], item)
        return LLMResult(
            parsed=cast(T, item),
            raw=item.model_dump_json(),
            usage=Usage(0, 0, 0),
            latency_ms=0,
            model=model,
            provider=self.provider,
        )

    def fits_single_request(self, pdf_path: Path, n_pages: int) -> bool:
        return n_pages <= self.max_pages
