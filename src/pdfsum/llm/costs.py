"""The price table and the cost of one call."""

from decimal import Decimal
from pathlib import Path
from typing import TypedDict

import yaml

from pdfsum.llm.base import Usage

_MILLION = Decimal(1_000_000)
_SIX_PLACES = Decimal("0.000001")
_KEYS = ("input", "output", "cache_read")


class ModelPrice(TypedDict):
    """USD per million tokens."""

    input: Decimal
    output: Decimal
    cache_read: Decimal


Prices = dict[str, ModelPrice]


def load_prices(path: Path) -> Prices:
    """Read ``config/prices.yaml``. Raises ``ValueError`` if a model lacks a price."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    prices: Prices = {}
    for model, row in data.items():
        for key in _KEYS:
            if key not in row:
                raise ValueError(f"{path}: model {model!r} has no {key!r} price")
        prices[str(model)] = ModelPrice(
            input=Decimal(str(row["input"])),
            output=Decimal(str(row["output"])),
            cache_read=Decimal(str(row["cache_read"])),
        )
    return prices


def cost_usd(model: str, usage: Usage, prices: Prices, *, provider: str | None = None) -> Decimal:
    """Cost in USD, to 6 places. Zero for an unknown model or any Ollama call."""
    price = prices.get(model)
    if price is None or provider == "ollama":
        return Decimal("0")
    total = (
        usage.input_tokens * price["input"]
        + usage.output_tokens * price["output"]
        + usage.cache_read_tokens * price["cache_read"]
    ) / _MILLION
    return total.quantize(_SIX_PLACES)
