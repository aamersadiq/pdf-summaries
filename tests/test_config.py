from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from pdfsum.config import Settings


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def test_defaults_match_env_example() -> None:
    s = Settings(_env_file=None)
    assert s.poll_interval_seconds == 30
    assert s.max_attempts == 3
    assert s.stop_grace_seconds == 90
    assert s.database_timeout_seconds == 10
    assert s.long_doc_pages == 20
    assert s.max_pages == 10
    assert s.judge_sample_rate == 0.05
    assert s.judge_prompt_version == "v1"
    assert s.llm_provider == "ollama"
    assert s.ollama_max_concurrency == 1
    assert s.ollama_max_pages_per_request == 5
    assert s.heartbeat_file == Path("/tmp/pdfsum-worker.heartbeat")
    assert s.langfuse_review_queue == "Summary review"
    assert s.review_sync_seconds == 60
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


def test_a_model_call_and_a_lock_renewal_fit_inside_the_lock() -> None:
    # A call may run CONNECT_TIMEOUT_SECONDS past LLM_TIMEOUT_SECONDS, and the lock is
    # renewed at most every LOCK_RENEW_SECONDS (5 + 30 = 35 s).
    ok = Settings(_env_file=None, llm_timeout_seconds=600, lock_ttl_seconds=900)
    assert ok.llm_timeout_seconds == 600
    for timeout in (870, 865, 900, 1000):
        with pytest.raises(ValueError, match="LLM_TIMEOUT_SECONDS .* LOCK_TTL_SECONDS") as info:
            Settings(_env_file=None, llm_timeout_seconds=timeout, lock_ttl_seconds=900)
        message = str(info.value)
        assert f"LLM_TIMEOUT_SECONDS ({timeout:g})" in message
        assert "connect timeout (5)" in message
        assert "lock renewal interval (30)" in message
        assert "LOCK_TTL_SECONDS (900)" in message
    assert Settings(_env_file=None, llm_timeout_seconds=864, lock_ttl_seconds=900)


def test_max_pages_must_be_at_least_one() -> None:
    with pytest.raises(ValueError, match="max_pages"):
        Settings(_env_file=None, max_pages=0)
    assert Settings(_env_file=None, max_pages=1).max_pages == 1


def test_env_max_pages_zero_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_PAGES", "0")
    with pytest.raises(ValueError, match="max_pages"):
        Settings(_env_file=None)


def test_review_sync_seconds_must_be_at_least_one() -> None:
    with pytest.raises(ValueError, match="review_sync_seconds"):
        Settings(_env_file=None, review_sync_seconds=0)


@pytest.mark.parametrize("rate", [-0.1, 1.1, float("nan")])
def test_judge_sample_rate_is_a_share(rate: float) -> None:
    with pytest.raises(ValueError, match="judge_sample_rate"):
        Settings(_env_file=None, judge_sample_rate=rate)


@pytest.mark.parametrize("name", ["stop_grace_seconds", "database_timeout_seconds"])
def test_time_limits_must_be_positive(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name.upper(), "0")
    with pytest.raises(ValueError, match=name):
        Settings(_env_file=None)


def test_a_bad_setting_prints_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """A check of the whole model would otherwise print every value, the key with them."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-value")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret-value@h/db")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "secret-value")
    for name, value in (("LLM_TIMEOUT_SECONDS", "9000"), ("MAX_PAGES", "secret-value")):
        with monkeypatch.context() as m:
            m.setenv(name, value)
            with pytest.raises(ValidationError) as info:
                Settings(_env_file=None)
        assert "secret-value" not in str(info.value)
        assert "input_value" not in str(info.value)


def test_the_live_spending_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None)
    assert (settings.live_daily_limit_usd, settings.live_monthly_limit_usd) == (
        Decimal(5),
        Decimal(50),
    )
    for name in ("live_daily_limit_usd", "live_monthly_limit_usd"):
        for bad in ("0", "-1", "NaN", "Infinity", "five"):
            with monkeypatch.context() as m:
                m.setenv(name.upper(), bad)
                with pytest.raises(ValidationError, match=name):
                    Settings(_env_file=None)
