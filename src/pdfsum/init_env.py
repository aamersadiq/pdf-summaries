"""`pdfsum init-env`: write `.env` from `.env.example` with random secrets."""

import os
import secrets
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


def _token() -> str:
    return secrets.token_urlsafe(24)


# Every secret that init fills in when it is empty. Each value makes a new secret.
SECRET_KEYS: dict[str, Callable[[], str]] = {
    "POSTGRES_PASSWORD": _token,
    "LANGFUSE_POSTGRES_PASSWORD": _token,
    "CLICKHOUSE_PASSWORD": _token,
    "MINIO_ROOT_PASSWORD": _token,
    "REDIS_AUTH": _token,
    "NEXTAUTH_SECRET": _token,
    "SALT": _token,
    "ENCRYPTION_KEY": lambda: secrets.token_hex(32),  # Langfuse needs 64 hex characters
    "LANGFUSE_PUBLIC_KEY": lambda: "pk-lf-" + _token(),
    "LANGFUSE_SECRET_KEY": lambda: "sk-lf-" + _token(),
    "LANGFUSE_INIT_USER_PASSWORD": _token,
}


# The user the worker runs as (compose `user:`). Filled from the project folder's owner.
APP_ID_KEYS = ("APP_UID", "APP_GID")
# The image's own user (Dockerfile). Used when the folder is owned by root: Docker Desktop
# shows bind mounts as root, and the worker must never run as root.
IMAGE_UID = IMAGE_GID = 10001


def _folder_owner(folder: Path) -> tuple[int, int]:
    st = folder.stat()
    return st.st_uid, st.st_gid


def _app_ids(folder: Path) -> dict[str, str]:
    uid, gid = _folder_owner(folder)
    if uid == 0:  # root-owned, or Windows (no owner ids): use the image's user
        uid, gid = IMAGE_UID, IMAGE_GID
    return {"APP_UID": str(uid), "APP_GID": str(gid)}


@dataclass
class InitResult:
    """What a run did. `generated` names the secrets made now; `values` holds every value.

    `values` contains secrets, so a caller must pick what it shows.
    """

    generated: list[str] = field(default_factory=list)
    values: dict[str, str] = field(default_factory=dict)


class EnvChanged(Exception):
    """Somebody else wrote the file while it was being completed."""


def init_env(path: Path, example: Path) -> InitResult:
    """Create or complete `path` from `example`. A value that is already set is never changed."""
    source = path if path.exists() else example
    text = source.read_text(encoding="utf-8")
    lines = text.splitlines()
    present = {line.partition("=")[0] for line in lines if "=" in line}
    # A key that an older .env lacks is added from the example, so upgrades keep working.
    if source is path:
        for line in example.read_text(encoding="utf-8").splitlines():
            key = line.partition("=")[0]
            if "=" in line and not line.startswith("#") and key not in present:
                lines.append(line)

    result = InitResult()
    app_ids = _app_ids(path.parent)
    out: list[str] = []
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and not line.startswith("#"):
            if key in SECRET_KEYS and not value.strip():
                value = SECRET_KEYS[key]()
                result.generated.append(key)
            elif key in APP_ID_KEYS and not value.strip():
                value = app_ids[key]
            result.values[key] = value
            line = f"{key}={value}"
        out.append(line)

    now = path.read_text(encoding="utf-8") if path.exists() else None
    if now != (text if source is path else None):
        raise EnvChanged(f"{path} was changed meanwhile and is left as it is.")
    _write_private(path, "\n".join(out) + "\n")
    return result


def _write_private(path: Path, text: str) -> None:
    """Write `path` atomically with mode 0600, so no reader sees a half-written file."""
    # LF line endings, so the file reads the same inside the container and on the host.
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".env.", suffix=".tmp")  # mode 0600
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        _give_to_folder_owner(temp, path.parent)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _give_to_folder_owner(file: Path, folder: Path) -> None:
    """When run as root in a container, hand the file to whoever owns the mounted folder."""
    if sys.platform != "win32" and os.geteuid() == 0:
        owner = folder.stat()
        os.chown(file, owner.st_uid, owner.st_gid)
