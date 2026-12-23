"""The dev container config matches the compose files and the launch configs."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).parent.parent


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _services(*files: str) -> dict[str, Any]:
    services: dict[str, Any] = {}
    for name in files:
        compose = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
        services.update(compose["services"])
    langfuse = yaml.safe_load((ROOT / "compose.langfuse.yaml").read_text(encoding="utf-8"))
    services.update(langfuse["services"])
    return services


def test_devcontainer_json_names_existing_service_and_files() -> None:
    config = _json(ROOT / ".devcontainer" / "devcontainer.json")
    files = config["dockerComposeFile"]
    assert files == ["../compose.yaml", "../compose.dev.yaml"]
    for name in files:
        assert (ROOT / ".devcontainer" / name).resolve().is_file()
    services = _services("compose.yaml", "compose.dev.yaml")
    assert config["service"] == "dev"
    assert config["workspaceFolder"] == "/workspace"
    assert ".:/workspace" in services["dev"]["volumes"]
    assert set(config["runServices"]) <= set(services)
    assert "dev" in config["runServices"]
    # The developer runs the worker under the debugger; a second one would race for files.
    assert "worker" not in config["runServices"]
    assert config["postCreateCommand"] == "uv sync --frozen"
    vscode = config["customizations"]["vscode"]
    assert set(vscode["extensions"]) == {
        "ms-python.python",
        "ms-python.debugpy",
        "charliermarsh.ruff",
        "ms-python.mypy-type-checker",
    }
    assert vscode["settings"]["python.defaultInterpreterPath"] == "/workspace/.venv/bin/python"


def test_launch_configs() -> None:
    launch = _json(ROOT / ".vscode" / "launch.json")
    configs = {c["name"]: c for c in launch["configurations"]}
    worker = configs["Debug worker"]
    assert (worker["type"], worker["module"], worker["args"]) == ("debugpy", "pdfsum.cli", ["run"])
    process = configs["Debug CLI: process file"]
    assert process["module"] == "pdfsum.cli"
    assert process["args"] == ["process", "${input:pdf}"]
    assert any(i["id"] == "pdf" for i in launch["inputs"])
    test = configs["Debug current test"]
    assert test["module"] == "pytest"
    assert test["justMyCode"] is False
    settings = _json(ROOT / ".vscode" / "settings.json")
    assert settings["python.testing.pytestEnabled"] is True


def test_cli_runs_as_a_module() -> None:
    """The launch configs start ``python -m pdfsum.cli``."""
    result = subprocess.run(
        [sys.executable, "-m", "pdfsum.cli", "version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip()


def test_gitignore_keeps_only_shared_vscode_files() -> None:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".vscode/" not in lines
    assert {".vscode/*", "!.vscode/launch.json", "!.vscode/settings.json"} <= set(lines)
