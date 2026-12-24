"""`pdfsum healthcheck`: healthy only while the worker's heartbeat is fresh."""

import os
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pdfsum.cli import app

runner = CliRunner()


@pytest.fixture
def heartbeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)  # so the repo's own .env is not read
    path = tmp_path / "hb"
    monkeypatch.setenv("HEARTBEAT_FILE", str(path))
    monkeypatch.setenv("POLL_INTERVAL_SECONDS", "30")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "10")
    return path


def test_fresh_heartbeat_is_healthy(heartbeat: Path) -> None:
    heartbeat.write_text("")
    result = runner.invoke(app, ["healthcheck"])
    assert result.exit_code == 0, result.output


def test_stale_heartbeat_is_unhealthy(heartbeat: Path) -> None:
    heartbeat.write_text("")
    old = time.time() - 121  # limit = max(2 * 30, 10) + 60 = 120
    os.utime(heartbeat, (old, old))
    result = runner.invoke(app, ["healthcheck"])
    assert result.exit_code == 1
    assert "stale" in result.output


def _age(path: Path, seconds: int) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old))


def test_limit_is_two_polls_when_that_is_longer_than_the_llm_timeout(heartbeat: Path) -> None:
    heartbeat.write_text("")
    _age(heartbeat, 115)  # under max(2 * 30, 10) + 60 = 120
    assert runner.invoke(app, ["healthcheck"]).exit_code == 0


def test_limit_covers_one_whole_llm_request(
    heartbeat: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call may take LLM_TIMEOUT_SECONDS; the beat is only at its start."""
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "600")
    heartbeat.write_text("")
    _age(heartbeat, 650)  # under max(60, 600) + 60 = 660
    assert runner.invoke(app, ["healthcheck"]).exit_code == 0
    _age(heartbeat, 670)
    result = runner.invoke(app, ["healthcheck"])
    assert result.exit_code == 1
    assert "limit 660s" in result.output


def test_missing_heartbeat_is_unhealthy(heartbeat: Path) -> None:
    result = runner.invoke(app, ["healthcheck"])
    assert result.exit_code == 1
    assert "no heartbeat" in result.output.lower()


def test_run_clears_the_heartbeat_even_when_it_cannot_start(
    heartbeat: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real I1 case: the provider cannot start (no API key), so `run` exits 2 at once."""
    heartbeat.write_text("")  # left by an earlier, healthy run of the same container
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    result = runner.invoke(app, ["run"])
    assert result.exit_code == 2
    assert not heartbeat.exists()
    assert runner.invoke(app, ["healthcheck"]).exit_code == 1
