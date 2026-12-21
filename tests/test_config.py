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
