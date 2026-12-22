import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parent.parent
ENV_EXAMPLE = ROOT / ".env.example"

# ${NAME}, ${NAME:-default}, ${NAME:?message}. Group 2 is the operator, if any.
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:?[-?+])?")


def _env_example_keys() -> set[str]:
    keys = set()
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keys.add(line.split("=", 1)[0])
    return keys


def _required_variables(path: Path, *, every_variable: bool) -> set[str]:
    """Variables the file uses that .env.example must document.

    In compose.yaml that is every variable. In Langfuse's file it is the ones
    without a default and the ones we changed (marked `# pdfsum:`); Langfuse's own
    tuning knobs keep their upstream defaults.
    """
    names = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        code = line.split(" #")[0]  # a variable named in a comment is not used
        for match in VARIABLE.finditer(code):
            has_default = match.group(2) in (":-", "-")
            if every_variable or not has_default or "# pdfsum:" in line:
                names.add(match.group(1))
    return names


def test_env_example_documents_every_compose_variable() -> None:
    used = _required_variables(ROOT / "compose.yaml", every_variable=True)
    used |= _required_variables(ROOT / "compose.langfuse.yaml", every_variable=False)
    missing = used - _env_example_keys()
    assert not missing, f"add these to .env.example: {sorted(missing)}"


def _services() -> dict[str, Any]:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["name"] == "pdfsum"
    assert compose["include"] == ["compose.langfuse.yaml"]
    services: dict[str, Any] = compose["services"]
    return services


def _mounts_docker_socket(service: dict[str, Any]) -> bool:
    return any("/var/run/docker.sock" in str(volume) for volume in service.get("volumes", []))


def test_only_test_service_mounts_docker_socket() -> None:
    services = _services()
    assert services["test"]["profiles"] == ["test"]
    assert _mounts_docker_socket(services["test"])
    langfuse = yaml.safe_load((ROOT / "compose.langfuse.yaml").read_text(encoding="utf-8"))
    everything = {**services, **langfuse["services"]}
    others = [
        name for name, svc in everything.items() if name != "test" and _mounts_docker_socket(svc)
    ]
    assert others == []


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("docker") is None, reason="needs the docker CLI")
@pytest.mark.parametrize("profiles", [[], ["--profile", "*"]], ids=["default", "all-profiles"])
def test_compose_parses_without_an_env_file(tmp_path: Path, profiles: list[str]) -> None:
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    result = subprocess.run(
        ["docker", "compose", "--env-file", str(empty), *profiles, "config", "-q"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
