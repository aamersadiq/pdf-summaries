from decimal import Decimal
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from pdfsum.config import Settings
from pdfsum.llm import costs
from pdfsum.llm.base import Usage
from pdfsum.llm.costs import Prices, cost_usd, load_prices

ROOT = Path(__file__).resolve().parents[2]

PRICES: Prices = {
    "test-model": {"input": Decimal("3"), "output": Decimal("15"), "cache_read": Decimal("0.3")},
}


def test_cost_from_table() -> None:
    assert cost_usd("test-model", Usage(1_000_000, 0, 0), PRICES) == Decimal("3")
    assert cost_usd("test-model", Usage(0, 1_000_000, 0), PRICES) == Decimal("15")


def test_cost_adds_input_output_and_cache_read() -> None:
    usage = Usage(input_tokens=2_000, output_tokens=500, cache_read_tokens=10_000)
    # 2000*3 + 500*15 + 10000*0.3 = 6000 + 7500 + 3000 = 16500 per million
    assert cost_usd("test-model", usage, PRICES) == Decimal("0.016500")


def test_cost_is_quantised_to_six_places() -> None:
    cost = cost_usd("test-model", Usage(1, 0, 0), PRICES)
    assert cost == Decimal("0.000003")
    assert cost.as_tuple().exponent == -6


def test_cost_unknown_model_is_zero() -> None:
    assert cost_usd("nope", Usage(1_000_000, 1_000_000, 0), PRICES) == Decimal("0")


def test_a_model_without_a_price_is_named_in_the_log_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(costs, "_warned", set())
    with capture_logs() as logs:
        for model in ("new-model", "new-model", "other-model", "test-model"):
            cost_usd(model, Usage(1, 1, 0), PRICES, provider="anthropic")
        cost_usd("local", Usage(1, 1, 0), PRICES, provider="ollama")  # free: nothing to say
        cost_usd("fake", Usage(1, 1, 0), PRICES, provider="fake")
    assert [(e["event"], e["log_level"], e["model"]) for e in logs] == [
        ("model_has_no_price", "warning", "new-model"),
        ("model_has_no_price", "warning", "other-model"),
    ]


def test_cost_ollama_model_is_zero_even_if_priced() -> None:
    prices: Prices = {"lfm3-vl:2b-q4_K_M": PRICES["test-model"]}
    assert cost_usd(
        "lfm3-vl:2b-q4_K_M", Usage(1_000_000, 0, 0), prices, provider="ollama"
    ) == Decimal("0")


def test_default_prices_file_exists_and_loads() -> None:
    path = ROOT / Settings(_env_file=None).prices_file
    assert path.is_file()
    prices = load_prices(path)
    assert set(prices) == {"claude-sonnet-5-5", "claude-opus-5-5"}
    sonnet = prices["claude-sonnet-5-5"]
    assert (sonnet["input"], sonnet["output"], sonnet["cache_read"]) == (
        Decimal("2.00"),
        Decimal("10.00"),
        Decimal("0.10"),
    )
    assert cost_usd("claude-sonnet-5-5", Usage(1_000_000, 0, 0), prices) == Decimal("2")


def test_load_prices_rejects_a_missing_key(tmp_path: Path) -> None:
    bad = tmp_path / "p.yaml"
    bad.write_text("m:\n  input: 1\n  output: 2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cache_read"):
        load_prices(bad)
