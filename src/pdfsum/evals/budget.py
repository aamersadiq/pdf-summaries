"""What an eval run spends, and the limit that stops it."""

from decimal import Decimal
from pathlib import Path
from threading import Lock

from pdfsum.llm.base import (
    CallKind,
    CallMeta,
    LLMClient,
    LLMResult,
    PdfInput,
    PermanentLLMError,
    SchemaError,
    T,
)
from pdfsum.llm.costs import Prices, cost_usd


class BudgetReached(Exception):
    """The spending limit is reached: no more model calls may be made."""


class Budget:
    """Counts every call of a run. Sections of a long PDF are summarised in several threads."""

    def __init__(self, limit_usd: Decimal, prices: Prices) -> None:
        if not (limit_usd.is_finite() and limit_usd > 0):
            raise ValueError("the spending limit must be a number above 0")
        self.limit_usd = limit_usd
        self.spent_usd = Decimal("0")
        self.refused = False
        """True once a call was refused. The run is then stopped, whatever error came out of the
        case: a split summary raises its first section's error, which may hide the refusal."""
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self._prices = prices
        self._lock = Lock()

    def check(self) -> None:
        """Raise ``BudgetReached`` once the spend has reached the limit.

        Calls that are already under way are not cut off, so the spend can end above the limit: by
        up to ``MAX_CONCURRENCY`` calls, as the sections of a split PDF are sent side by side.
        """
        with self._lock:
            if self.spent_usd >= self.limit_usd:
                self.refused = True
                raise BudgetReached

    def add(self, used: CallMeta | None) -> None:
        """Count one call. ``used`` is None for a call that got no answer: it has no known cost."""
        with self._lock:
            self.calls += 1
            if used is not None:
                self.input_tokens += used.usage.input_tokens
                self.output_tokens += used.usage.output_tokens
                self.spent_usd += cost_usd(
                    used.model, used.usage, self._prices, provider=used.provider
                )


class BudgetedClient:
    """An ``LLMClient`` that asks the budget before each call and tells it what the call cost."""

    def __init__(self, client: LLMClient, budget: Budget) -> None:
        self._client = client
        self._budget = budget
        self.provider = client.provider
        self.max_pages = client.max_pages
        self.max_concurrency = client.max_concurrency

    def generate(
        self,
        *,
        kind: CallKind,
        prompt: str,
        schema: type[T],
        model: str,
        pdf: PdfInput | None = None,
    ) -> LLMResult[T]:
        self._budget.check()
        used: CallMeta | None = None
        try:
            result = self._client.generate(
                kind=kind, prompt=prompt, schema=schema, model=model, pdf=pdf
            )
            used = result.call
            return result
        except (SchemaError, PermanentLLMError) as exc:
            used = exc.call
            raise
        finally:
            self._budget.add(used)

    def fits_single_request(self, pdf_path: Path, n_pages: int) -> bool:
        return self._client.fits_single_request(pdf_path, n_pages)
