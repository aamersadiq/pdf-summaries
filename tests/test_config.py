from pathlib import Path

import pytest

from pdfsum.config import Settings


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def test_defaults_match_env_example() -> None:
    s = Settings(_env_file=None)
    assert s.poll_interval_seconds == 30
    assert s.max_attempts == 3
    assert s.long_doc_pages == 20
    assert s.judge_sample_rate == 0.05
    assert s.llm_provider == "ollama"
    assert s.langfuse_review_queue == "Summary review"


def test_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_ATTEMPTS", "5")
    assert Settings(_env_file=None).max_attempts == 5


ENV_EXAMPLE = Path(__file__).parent.parent / ".env.example"


def _env_example_keys() -> list[str]:
    keys = []
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keys.append(line.split("=", 1)[0])
    return keys


def test_env_example_keys_are_all_settings_fields() -> None:
    assert set(_env_example_keys()) == {name.upper() for name in Settings.model_fields}


def test_env_example_values_equal_defaults() -> None:
    from_file = Settings(_env_file=ENV_EXAMPLE)
    defaults = Settings(_env_file=None)
    for name in Settings.model_fields:
        a, b = getattr(from_file, name), getattr(defaults, name)
        if hasattr(a, "get_secret_value"):
            a, b = a.get_secret_value(), b.get_secret_value()
        assert a == b, name
