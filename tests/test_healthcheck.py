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
    return path


def test_fresh_heartbeat_is_healthy(heartbeat: Path) -> None:
    heartbeat.write_text("")
    result = runner.invoke(app, ["healthcheck"])
    assert result.exit_code == 0, result.output


def test_stale_heartbeat_is_unhealthy(heartbeat: Path) -> None:
    heartbeat.write_text("")
    old = time.time() - 2 * 30 - 11  # older than two poll intervals plus the margin
    os.utime(heartbeat, (old, old))
    result = runner.invoke(app, ["healthcheck"])
    assert result.exit_code == 1
    assert "stale" in result.output


def test_missing_heartbeat_is_unhealthy(heartbeat: Path) -> None:
    result = runner.invoke(app, ["healthcheck"])
    assert result.exit_code == 1
    assert "no heartbeat" in result.output.lower()
