import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from pdfsum.config import Settings
from pdfsum.db.engine import ANSWER_MARGIN_SECONDS, CONNECT_SECONDS
from pdfsum.limits import CONNECT_TIMEOUT_SECONDS
from pdfsum.tracing.langfuse_tracer import WAIT_SECONDS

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
    # A key with no value is passed through from .env, so it must be documented too.
    for service in {**_services(), **_dev_services()}.values():
        used |= {k for k, v in _environment(service).items() if v is None}
    missing = used - _env_example_keys()
    assert not missing, f"add these to .env.example: {sorted(missing)}"


def _services() -> dict[str, Any]:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["name"] == "pdfsum"
    assert compose["include"] == ["compose.langfuse.yaml"]
    services: dict[str, Any] = compose["services"]
    return services


def _dev_services() -> dict[str, Any]:
    """The dev container: one service of compose.yaml, behind the `dev` profile."""
    return {"dev": _services()["dev"]}


def _environment(service: dict[str, Any]) -> dict[str, Any]:
    env = service.get("environment", {})
    if isinstance(env, list):
        return dict((item.split("=", 1) + [None])[:2] for item in env)
    return dict(env)


def _mounts_docker_socket(service: dict[str, Any]) -> bool:
    return any("/var/run/docker.sock" in str(volume) for volume in service.get("volumes", []))


def test_only_test_and_dev_services_mount_docker_socket() -> None:
    services = _services()
    dev = _dev_services()
    assert services["test"]["profiles"] == ["test"]
    assert _mounts_docker_socket(services["test"])
    assert _mounts_docker_socket(dev["dev"])
    langfuse = yaml.safe_load((ROOT / "compose.langfuse.yaml").read_text(encoding="utf-8"))
    everything = {**services, **dev, **langfuse["services"]}
    others = [
        name
        for name, svc in everything.items()
        if name not in ("test", "dev") and _mounts_docker_socket(svc)
    ]
    assert others == []


DB_URL = "postgresql://pdfsum:${POSTGRES_PASSWORD:-}@postgres:5432/pdfsum"
FOLDERS = {
    "INPUT_DIR": "/data/input",
    "PROCESSED_DIR": "/data/processed",
    "FAILED_DIR": "/data/failed",
}
# The PDF folders sit under one parent. Its host location is the compose-only PDF_DATA_DIR
# (default ./data); inside the containers the paths never change.
PDF_DATA_DIR = "${PDF_DATA_DIR:-./data}"
FOLDER_MOUNTS = [
    f"{PDF_DATA_DIR}/input:/data/input",
    f"{PDF_DATA_DIR}/processed:/data/processed",
    f"{PDF_DATA_DIR}/failed:/data/failed",
]


def test_migrate_service() -> None:
    migrate = _services()["migrate"]
    assert migrate["image"] == "pdfsum-app:local"
    assert migrate["build"]["target"] == "runtime"
    assert migrate["entrypoint"] == ["alembic"]
    assert migrate["command"] == ["upgrade", "head"]
    assert migrate["restart"] == "no"
    assert migrate["environment"] == {"DATABASE_URL": DB_URL}
    assert migrate["depends_on"] == {"postgres": {"condition": "service_healthy"}}
    assert "profiles" not in migrate


def test_ollama_init_pulls_only_missing_models() -> None:
    init = _services()["ollama-init"]
    assert init["image"] == _services()["ollama"]["image"] == "ollama/ollama:0.40.25"
    assert init["profiles"] == ["ollama"]
    assert init["restart"] == "no"
    assert init["environment"] == {
        "OLLAMA_HOST": "http://ollama:11434",
        "OLLAMA_SUMMARY_MODEL": "${OLLAMA_SUMMARY_MODEL:-lfm3-vl:2b-q4_K_M}",
        "OLLAMA_JUDGE_MODEL": "${OLLAMA_JUDGE_MODEL:-lfm3-vl:2b-q4_K_M}",
    }
    assert init["depends_on"] == {"ollama": {"condition": "service_healthy"}}
    assert init["entrypoint"] == [
        "sh",
        "-c",
        'set -e; for model in "$$OLLAMA_SUMMARY_MODEL" "$$OLLAMA_JUDGE_MODEL"; do '
        'ollama show "$$model" >/dev/null 2>&1 || ollama pull "$$model"; done',
    ]


def test_worker_service() -> None:
    worker = _services()["worker"]
    assert worker["image"] == "pdfsum-app:local"
    assert worker["build"]["target"] == "runtime"
    assert worker["command"] == ["run"]
    assert worker["restart"] == "unless-stopped"
    assert worker["volumes"] == FOLDER_MOUNTS
    assert "ports" not in worker and "profiles" not in worker
    assert worker["depends_on"] == {
        "postgres": {"condition": "service_healthy"},
        "migrate": {"condition": "service_completed_successfully"},
        "ollama-init": {"condition": "service_completed_successfully", "required": False},
        "langfuse-web": {"condition": "service_healthy"},
        # Not required: whatever happens to the set-up, the worker starts.
        "langfuse-setup": {"condition": "service_completed_successfully", "required": False},
    }
    env = _environment(worker)
    assert env["DATABASE_URL"] == DB_URL
    for key, value in FOLDERS.items():
        assert env[key] == value


def test_langfuse_setup_service_retries_and_never_fails() -> None:
    setup = _services()["langfuse-setup"]
    assert setup["image"] == "pdfsum-app:local"
    assert setup["command"] == ["langfuse", "setup", "--retry-seconds", "60", "--exit-zero"]
    assert setup["restart"] == "no"
    assert setup["user"] == "${APP_UID:-10001}:${APP_GID:-10001}"
    assert setup["depends_on"] == {"langfuse-web": {"condition": "service_healthy"}}
    assert "profiles" not in setup and "ports" not in setup
    # Only what it needs: no database password, no Claude key.
    assert set(_environment(setup)) == {
        "LANGFUSE_ENABLED",
        "LANGFUSE_HOST",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_REVIEW_QUEUE",
    }


def test_pdf_folder_mounts_use_pdf_data_dir_in_worker_and_dev() -> None:
    for service in (_services()["worker"], _dev_services()["dev"]):
        mounts = [v for v in service["volumes"] if str(v).endswith(tuple(FOLDERS.values()))]
        assert len(mounts) == 3
        assert all(m.startswith(PDF_DATA_DIR + "/") for m in mounts), mounts


def test_pdf_data_dir_is_a_compose_only_key_with_an_empty_default() -> None:
    marker = "# ==== Docker Compose only (not read by the app) ===="
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    compose_part = text.split(marker)[1]
    assert "\nPDF_DATA_DIR=\n" in compose_part
    assert "PDF_DATA_DIR" not in text.split(marker)[0]


def test_worker_and_migrate_run_as_the_project_folders_owner() -> None:
    services = _services()
    for name in ("worker", "migrate"):
        assert services[name]["user"] == "${APP_UID:-10001}:${APP_GID:-10001}"


def test_worker_healthcheck_uses_the_heartbeat() -> None:
    check = _services()["worker"]["healthcheck"]
    assert check["test"] == ["CMD", "pdfsum", "healthcheck"]
    assert "start_period" in check


def _named_volumes(service: dict[str, Any]) -> set[str]:
    names = set()
    for volume in service.get("volumes", []):
        source = volume.split(":", 1)[0] if isinstance(volume, str) else volume.get("source", "")
        # "${VAR:-./data}/x" is a host path (a bind mount), not a named volume.
        if source and not source.startswith((".", "/", "~", "$")):
            names.add(source)
    return names


def test_every_named_volume_is_declared_in_compose_yaml() -> None:
    """So `docker compose down -v` removes every volume, dev-venv too."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    langfuse = yaml.safe_load((ROOT / "compose.langfuse.yaml").read_text(encoding="utf-8"))
    declared = set(compose["volumes"]) | set(langfuse.get("volumes", {}))
    used: set[str] = set()
    for service in {**_services(), **_dev_services(), **langfuse["services"]}.values():
        used |= _named_volumes(service)
    assert used - declared == set()


def test_worker_gets_every_app_setting() -> None:
    """Each setting is set by Compose or passed through from .env, so .env always applies."""
    settings = {name.upper() for name in Settings.model_fields}
    assert set(_environment(_services()["worker"])) == settings


def test_dev_service_is_profile_only_and_publishes_no_ports() -> None:
    dev = _dev_services()["dev"]
    assert dev["profiles"] == ["dev"]
    assert dev["build"]["target"] == "dev"
    assert dev["command"] == ["sleep", "infinity"]
    assert "ports" not in dev and "expose" not in dev
    assert ".:/workspace" in dev["volumes"]
    assert "dev-venv:/workspace/.venv" in dev["volumes"]
    for mount in FOLDER_MOUNTS:
        assert mount in dev["volumes"]
    assert dev["user"] == "root"
    assert dev["environment"]["TESTCONTAINERS_HOST_OVERRIDE"] == "host.docker.internal"
    assert dev["extra_hosts"] == ["host.docker.internal:host-gateway"]
    assert dev["depends_on"] == {
        "postgres": {"condition": "service_healthy"},
        "migrate": {"condition": "service_completed_successfully"},
    }


def test_dev_service_has_the_worker_environment() -> None:
    worker = _environment(_services()["worker"])
    dev = _environment(_dev_services()["dev"])
    assert {k: dev.get(k, "<missing>") for k in worker} == worker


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


REMOVE_EVERYTHING = 'docker compose --profile "*" down -v --remove-orphans'


def test_documented_remove_everything_command_reaches_every_volume() -> None:
    """`down -v` only removes volumes of services in the loaded files and active profiles.

    So the one documented command names every profile: then the dev container,
    `dev-venv` and (with `COMPOSE_PROFILES` empty) `ollama-models` go too.
    """
    for doc in (ROOT / "README.md", ROOT / "build_docs" / "ARCHITECTURE.md"):
        text = doc.read_text(encoding="utf-8")
        assert REMOVE_EVERYTHING in text, doc.name
        assert "`docker compose down -v --remove-orphans`" not in text, doc.name


def test_compose_dev_yaml_is_gone_and_nothing_references_it() -> None:
    """The `dev` service moved into compose.yaml (user decision, 2026-12-24)."""
    old = "compose" + ".dev.yaml"
    assert not (ROOT / old).exists()
    files = [
        "compose.yaml",
        "compose.langfuse.yaml",
        "Dockerfile",
        "README.md",
        "build_docs/ARCHITECTURE.md",
        "build_docs/TECH_STACK.md",
        ".devcontainer/devcontainer.json",
    ]
    for name in files:
        path = ROOT / name
        if path.is_file():
            assert old not in path.read_text(encoding="utf-8"), name


def _all_services() -> dict[str, Any]:
    langfuse = yaml.safe_load((ROOT / "compose.langfuse.yaml").read_text(encoding="utf-8"))
    return {**_services(), **langfuse["services"]}


def test_only_langfuse_web_and_postgres_publish_ports_on_loopback() -> None:
    published = {n: s["ports"] for n, s in _all_services().items() if "ports" in s}
    assert set(published) == {"langfuse-web", "postgres"}
    for name, ports in published.items():
        assert len(ports) == 1, name
        assert re.fullmatch(r"127\.0\.0\.1:\$\{[A-Z_]+:-\d+\}:\d+", ports[0]), (name, ports)
    assert published["postgres"] == ["127.0.0.1:${POSTGRES_HOST_PORT:-5433}:5432"]


def test_postgres_host_port_is_a_compose_only_key_with_an_empty_default() -> None:
    marker = "# ==== Docker Compose only (not read by the app) ===="
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "\nPOSTGRES_HOST_PORT=\n" in text.split(marker)[1]
    assert "POSTGRES_HOST_PORT" not in text.split(marker)[0]


def test_runtime_image_copies_prompts() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile.split("AS runtime")[1].split("AS dev-build")[0]
    assert "COPY prompts ./prompts" in runtime


def test_runtime_image_copies_config() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile.split("AS runtime")[1].split("AS dev-build")[0]
    assert "COPY config ./config" in runtime


EVAL_MOUNTS = ["./evals:/app/evals", "${EVAL_DATA_DIR:-./evals/dataset}:/data/eval"]


def test_eval_service_is_one_shot_and_opt_in() -> None:
    service = _services()["eval"]
    assert service["profiles"] == ["eval"]
    assert service["image"] == "pdfsum-app:local"
    assert service["build"]["target"] == "runtime"
    assert service["restart"] == "no"
    assert service["user"] == "${APP_UID:-10001}:${APP_GID:-10001}"
    assert service["entrypoint"] == ["pdfsum", "eval"]
    assert service["command"] == ["--help"]
    assert service["volumes"] == EVAL_MOUNTS
    assert "ports" not in service
    assert service["init"] is True  # a stop in the first seconds is heard too
    assert _environment(service) == _environment(_services()["worker"])
    assert service["depends_on"] == {
        "postgres": {"condition": "service_healthy"},
        "migrate": {"condition": "service_completed_successfully"},
        "ollama-init": {"condition": "service_completed_successfully", "required": False},
        "langfuse-web": {"condition": "service_healthy"},
    }


def test_dataset_folder_is_the_same_in_every_app_service() -> None:
    for service in (_services()["eval"], _dev_services()["dev"]):
        assert EVAL_MOUNTS[1] in service["volumes"]
    for name in ("worker", "eval", "dev"):
        assert _environment(_services()[name])["EVAL_DATASET_DIR"] == "/data/eval"
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "\nEVAL_DATA_DIR=\n" in text.split("# ==== Docker Compose only")[1]


@pytest.mark.skipif(
    shutil.which("git") is None or not (ROOT / ".git").exists(), reason="needs a git checkout"
)
def test_no_pdf_in_the_dataset_can_be_committed() -> None:
    def ignored(name: str) -> bool:
        return (
            subprocess.run(["git", "check-ignore", "-q", name], cwd=ROOT, check=False).returncode
            == 0
        )

    for name in ("a.pdf", "incoming/a.PDF", "incoming/notes.txt", "results-001.pdf"):
        assert ignored(f"evals/dataset/{name}"), name
    for name in ("dataset/.gitkeep", "dataset/incoming/.gitkeep", "cases/.gitkeep"):
        assert not ignored(f"evals/{name}"), name


def test_a_stopped_eval_run_has_time_to_save() -> None:
    """Without it, Compose gives the containers of `docker compose run` one second."""
    assert _services()["eval"]["stop_grace_period"] == "30s"


def test_the_worker_hears_a_stop_from_its_first_second() -> None:
    """R113. As process 1, Python would never get a SIGTERM that comes before its handler."""
    assert _services()["worker"]["init"] is True


def test_docker_waits_longer_than_a_stopped_worker_needs() -> None:
    """R112: stop_grace_period >= STOP_GRACE_SECONDS + DATABASE_TIMEOUT_SECONDS + 20.
    The app cannot read Compose's limit, so this keeps the defaults in step."""
    default = re.fullmatch(
        r"\$\{WORKER_STOP_GRACE_PERIOD:-(\d+)s\}", _services()["worker"]["stop_grace_period"]
    )
    assert default is not None
    settings = Settings(_env_file=None)
    # After the grace: a connect that cannot be cut; the calls written and the document given back,
    # by a database that has just frozen (one answer waited for, two connects); then Langfuse.
    after = CONNECT_TIMEOUT_SECONDS + ANSWER_MARGIN_SECONDS + 2 * CONNECT_SECONDS + WAIT_SECONDS
    assert after <= 20
    # A database that freezes during the save: no connect to a model, three to the database.
    assert ANSWER_MARGIN_SECONDS + 3 * CONNECT_SECONDS + WAIT_SECONDS <= 20
    needed = settings.stop_grace_seconds + settings.database_timeout_seconds + 20
    assert int(default.group(1)) >= needed


def test_the_time_to_stop_is_a_compose_only_key() -> None:
    marker = "# ==== Docker Compose only (not read by the app) ===="
    app, compose = ENV_EXAMPLE.read_text(encoding="utf-8").split(marker)
    assert "\nWORKER_STOP_GRACE_PERIOD=\n" in compose and "\nSTOP_GRACE_SECONDS=90\n" in app


@pytest.mark.parametrize("file", ["compose.yaml", "compose.langfuse.yaml"])
def test_every_service_has_a_limit_on_its_log_files(file: str) -> None:
    services = yaml.safe_load((ROOT / file).read_text(encoding="utf-8"))["services"]
    for name, service in services.items():
        logging = service.get("logging", {})
        assert logging.get("driver") == "json-file", name
        assert set(logging["options"]) == {"max-size", "max-file"}, name


def test_langfuse_sends_no_telemetry_by_default() -> None:
    services = yaml.safe_load((ROOT / "compose.langfuse.yaml").read_text(encoding="utf-8"))[
        "services"
    ]
    for name in ("langfuse-web", "langfuse-worker"):
        assert services[name]["environment"]["TELEMETRY_ENABLED"] == "${TELEMETRY_ENABLED:-false}"
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "\nTELEMETRY_ENABLED=false\n" in example
