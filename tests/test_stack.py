"""Bring the real compose stack up (opt-in: it starts, stops and restarts the `pdfsum` project).

Run with ``PDFSUM_STACK_TESTS=1 uv run pytest tests/test_stack.py``. The stack reads `.env`
as it is; nothing is forced here. The tests never delete volumes, so data and the pulled
model are kept. A check from a clean state (``down -v``) is a manual step: see the README.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("PDFSUM_STACK_TESTS") != "1", reason="set PDFSUM_STACK_TESTS=1 to run"
    ),
    pytest.mark.skipif(shutil.which("docker") is None, reason="needs the docker CLI"),
]


def _run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=ROOT,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=1800,
    )


def _compose(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return _run(["docker", "compose", *args], env)


def _down() -> None:
    result = _compose("down")
    assert result.returncode == 0, result.stderr[-3000:]


def _worker_state() -> dict[str, object]:
    container = _compose("ps", "-q", "worker").stdout.strip()
    assert container, "no worker container"
    inspect = _run(["docker", "inspect", container])
    [info] = json.loads(inspect.stdout)
    return {"health": info["State"]["Health"]["Status"], "restarts": info["RestartCount"]}


@pytest.mark.parametrize("profiles", [None, ""], ids=["default-profiles", "no-profiles"])
def test_up_wait_exits_0_with_a_healthy_worker(profiles: str | None) -> None:
    env = {} if profiles is None else {"COMPOSE_PROFILES": profiles}
    _down()
    result = _compose("up", "-d", "--wait", env=env)
    assert result.returncode == 0, result.stderr[-3000:]
    assert _worker_state() == {"health": "healthy", "restarts": 0}


def test_model_is_not_downloaded_again_after_down_and_up() -> None:
    assert _compose("up", "-d", "--wait").returncode == 0  # the model is there now
    _down()
    result = _compose("up", "-d", "--wait")
    assert result.returncode == 0, result.stderr[-3000:]
    logs = _compose("logs", "--no-log-prefix", "ollama-init")
    assert "pulling" not in logs.stdout


def test_up_wait_fails_when_the_worker_cannot_start() -> None:
    """The real I1 case: Claude with no API key makes `pdfsum run` exit 2 at start.

    The healthcheck itself works (settings are valid) and sees no heartbeat, so the worker
    never becomes healthy and `up --wait` fails instead of reporting success.
    """
    _down()
    try:
        result = _compose(
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "240",
            env={"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": ""},
        )
        assert result.returncode != 0
        assert "unhealthy" in result.stderr or "exited" in result.stderr.lower()
        logs = _compose("logs", "--no-log-prefix", "worker").stdout
        assert "LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY" in logs
        assert _worker_state()["health"] != "healthy"
    finally:
        _compose("up", "-d", "--wait")  # leave the stack as it was
