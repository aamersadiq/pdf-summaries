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
    assert s.max_pages == 10
    assert s.judge_sample_rate == 0.05
    assert s.llm_provider == "ollama"
    assert s.ollama_max_concurrency == 1
    assert s.ollama_max_pages_per_request == 5
    assert s.heartbeat_file == Path("/tmp/pdfsum-worker.heartbeat")
    assert s.langfuse_review_queue == "Summary review"
    assert s.prompts_dir == Path("prompts")
    assert s.prices_file == Path("config/prices.yaml")
    assert s.tone_denylist_file == Path("config/tone_denylist.txt")


def test_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_ATTEMPTS", "5")
    assert Settings(_env_file=None).max_attempts == 5


ENV_EXAMPLE = Path(__file__).parent.parent / ".env.example"


# Keys below this line are read by Docker Compose, not by the app.
COMPOSE_ONLY_MARKER = "# ==== Docker Compose only (not read by the app) ===="


def _app_part_of_env_example() -> str:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert COMPOSE_ONLY_MARKER in text
    return text.split(COMPOSE_ONLY_MARKER)[0]


def _env_example_keys() -> list[str]:
    keys = []
    for line in _app_part_of_env_example().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keys.append(line.split("=", 1)[0])
    return keys


def test_pdf_folders_default_to_one_parent_folder() -> None:
    settings = Settings(_env_file=None)
    assert settings.input_dir == Path("./data/input")
    assert settings.processed_dir == Path("./data/processed")
    assert settings.failed_dir == Path("./data/failed")


def test_env_example_keys_are_all_settings_fields() -> None:
    assert set(_env_example_keys()) == {name.upper() for name in Settings.model_fields}


def test_env_example_values_equal_defaults(tmp_path: Path) -> None:
    app_env = tmp_path / "app.env"
    app_env.write_text(_app_part_of_env_example(), encoding="utf-8")
    from_file = Settings(_env_file=app_env)
    defaults = Settings(_env_file=None)
    for name in Settings.model_fields:
        a, b = getattr(from_file, name), getattr(defaults, name)
        if hasattr(a, "get_secret_value"):
            a, b = a.get_secret_value(), b.get_secret_value()
        assert a == b, name


def test_llm_timeout_must_be_shorter_than_the_lock() -> None:
    with pytest.raises(ValueError, match="LLM_TIMEOUT_SECONDS must be shorter than LOCK_TTL"):
        Settings(_env_file=None, llm_timeout_seconds=900, lock_ttl_seconds=900)
    with pytest.raises(ValueError, match="LLM_TIMEOUT_SECONDS must be shorter than LOCK_TTL"):
        Settings(_env_file=None, llm_timeout_seconds=1000, lock_ttl_seconds=900)
    ok = Settings(_env_file=None, llm_timeout_seconds=899, lock_ttl_seconds=900)
    assert ok.llm_timeout_seconds == 899


def test_max_pages_must_be_at_least_one() -> None:
    with pytest.raises(ValueError, match="max_pages"):
        Settings(_env_file=None, max_pages=0)
    assert Settings(_env_file=None, max_pages=1).max_pages == 1


def test_env_max_pages_zero_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_PAGES", "0")
    with pytest.raises(ValueError, match="max_pages"):
        Settings(_env_file=None)
