"""Bring the real compose stack up (opt-in: it starts, stops and restarts the `pdfsum` project).

Run with ``PDFSUM_STACK_TESTS=1 uv run pytest tests/test_stack.py``. It never deletes volumes,
so data and the pulled model are kept. A check from a clean state (``down -v``) is a manual
step: see the README.
"""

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

# Until Phase 2 the worker has only the fake summariser.
_ENV = {"LLM_PROVIDER": "fake"}


def _compose(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", *args],
        cwd=ROOT,
        env={**os.environ, **_ENV, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=1800,
    )


@pytest.mark.parametrize("profiles", [None, ""], ids=["default-profiles", "no-profiles"])
def test_up_wait_exits_0(profiles: str | None) -> None:
    env = {} if profiles is None else {"COMPOSE_PROFILES": profiles}
    result = _compose("up", "-d", "--wait", env=env)
    assert result.returncode == 0, result.stderr[-3000:]


def test_model_is_not_downloaded_again_after_down_and_up() -> None:
    assert _compose("up", "-d", "--wait").returncode == 0  # the model is there now
    assert _compose("down").returncode == 0
    result = _compose("up", "-d", "--wait")
    assert result.returncode == 0, result.stderr[-3000:]
    logs = _compose("logs", "--no-log-prefix", "ollama-init")
    assert "pulling" not in logs.stdout
