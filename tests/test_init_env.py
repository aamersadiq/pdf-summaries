import os
import re
import shutil
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pdfsum import init_env as init_env_module
from pdfsum.cli import app
from pdfsum.init_env import SECRET_KEYS, EnvChanged, init_env

ENV_EXAMPLE = Path(__file__).parent.parent / ".env.example"
runner = CliRunner()


def _values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key] = value
    return values


@pytest.fixture
def env_path(tmp_path: Path) -> Path:
    shutil.copy(ENV_EXAMPLE, tmp_path / ".env.example")
    return tmp_path / ".env"


def test_init_env_fills_missing_secrets(env_path: Path) -> None:
    result = runner.invoke(app, ["init-env", "--path", str(env_path)])
    assert result.exit_code == 0, result.output
    values = _values(env_path)
    generated = [values[key] for key in SECRET_KEYS]
    assert all(generated)
    assert len(set(generated)) == len(generated)
    assert values["LANGFUSE_PUBLIC_KEY"].startswith("pk-lf-")
    assert values["LANGFUSE_SECRET_KEY"].startswith("sk-lf-")
    assert re.fullmatch(r"[0-9a-f]{64}", values["ENCRYPTION_KEY"])
    # Keys that are not secrets are copied as they are.
    assert values["POLL_INTERVAL_SECONDS"] == "30"
    # ANTHROPIC_API_KEY is for the user to fill in.
    assert values["ANTHROPIC_API_KEY"] == ""


def test_init_env_keeps_existing_values(env_path: Path) -> None:
    runner.invoke(app, ["init-env", "--path", str(env_path)])
    first = env_path.read_text(encoding="utf-8")

    runner.invoke(app, ["init-env", "--path", str(env_path)])
    assert env_path.read_text(encoding="utf-8") == first

    # A value set by hand survives; only the empty one is filled.
    edited = first.replace(
        f"POSTGRES_PASSWORD={_values(env_path)['POSTGRES_PASSWORD']}", "POSTGRES_PASSWORD=mine"
    ).replace("REDIS_AUTH=" + _values(env_path)["REDIS_AUTH"], "REDIS_AUTH=")
    env_path.write_text(edited, encoding="utf-8")
    runner.invoke(app, ["init-env", "--path", str(env_path)])
    values = _values(env_path)
    assert values["POSTGRES_PASSWORD"] == "mine"
    assert values["REDIS_AUTH"] != ""


def test_init_env_never_prints_secrets(env_path: Path) -> None:
    result = runner.invoke(app, ["init-env", "--path", str(env_path)])
    values = _values(env_path)
    admin = values["LANGFUSE_INIT_USER_PASSWORD"]
    # Only the admin password may appear in the output.
    others = [values[key] for key in SECRET_KEYS if key != "LANGFUSE_INIT_USER_PASSWORD"]
    assert not any(secret in result.output for secret in others)
    assert admin in result.output
    assert values["LANGFUSE_INIT_USER_EMAIL"] in result.output
    assert "http://localhost:3000" in result.output

    # A second run generates nothing, so the admin password is not shown again.
    again = runner.invoke(app, ["init-env", "--path", str(env_path)])
    assert admin not in again.output


@pytest.mark.skipif(os.name == "nt", reason="file modes do not apply on Windows")
def test_init_env_file_is_private_and_leaves_no_temp_file(env_path: Path) -> None:
    runner.invoke(app, ["init-env", "--path", str(env_path)])
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    assert sorted(p.name for p in env_path.parent.iterdir()) == [".env", ".env.example"]


@pytest.mark.skipif(os.name == "nt", reason="root and chown do not apply on Windows")
def test_init_env_gives_the_file_to_the_folders_owner_when_root(
    env_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chowned: list[tuple[str, int, int]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "chown", lambda p, u, g: chowned.append((str(p), u, g)), raising=False)
    runner.invoke(app, ["init-env", "--path", str(env_path)])
    owner = env_path.parent.stat()
    assert chowned
    assert chowned[0][1:] == (owner.st_uid, owner.st_gid)


@pytest.mark.parametrize(
    ("owner", "expected"),
    [((1000, 1001), ("1000", "1001")), ((0, 0), ("10001", "10001"))],
    ids=["linux-host-user", "root-or-docker-desktop"],
)
def test_init_env_writes_the_folder_owner_as_app_uid(
    env_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: tuple[int, int],
    expected: tuple[str, str],
) -> None:
    """The worker runs as the project folder's owner, so it can write the PDF folders.

    A root-owned folder (Docker Desktop shows bind mounts as root) gets the image's own
    user instead: the worker never runs as root.
    """
    monkeypatch.setattr(init_env_module, "_folder_owner", lambda folder: owner)
    runner.invoke(app, ["init-env", "--path", str(env_path)])
    values = _values(env_path)
    assert (values["APP_UID"], values["APP_GID"]) == expected


def test_init_env_keeps_app_uid_set_by_hand(
    env_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(init_env_module, "_folder_owner", lambda folder: (1000, 1000))
    runner.invoke(app, ["init-env", "--path", str(env_path)])
    text = env_path.read_text(encoding="utf-8").replace("APP_UID=1000", "APP_UID=2000")
    env_path.write_text(text, encoding="utf-8")
    runner.invoke(app, ["init-env", "--path", str(env_path)])
    assert _values(env_path)["APP_UID"] == "2000"


def test_init_env_leaves_pdf_data_dir_empty_so_compose_uses_its_default(env_path: Path) -> None:
    runner.invoke(app, ["init-env", "--path", str(env_path)])
    assert _values(env_path)["PDF_DATA_DIR"] == ""


def test_init_env_leaves_postgres_host_port_empty_so_compose_uses_its_default(
    env_path: Path,
) -> None:
    runner.invoke(app, ["init-env", "--path", str(env_path)])
    assert _values(env_path)["POSTGRES_HOST_PORT"] == ""


@pytest.mark.parametrize("exists", [False, True])
def test_init_env_never_overwrites_a_file_that_was_edited_meanwhile(
    env_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool
) -> None:
    if exists:
        env_path.write_text("A=1\n", encoding="utf-8")
    app_ids = init_env_module._app_ids

    def edited(folder: Path) -> dict[str, str]:
        env_path.write_text("MINE=1\n", encoding="utf-8")
        return app_ids(folder)

    monkeypatch.setattr(init_env_module, "_app_ids", edited)
    with pytest.raises(EnvChanged):
        init_env(env_path, env_path.with_name(".env.example"))
    assert env_path.read_text(encoding="utf-8") == "MINE=1\n"
