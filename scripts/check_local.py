"""Check the local setup: Postgres, Ollama, Langfuse and the Langfuse keys.

Run: uv run python scripts/check_local.py
Prints OK or FAIL for each check. Exits 1 if any check fails. Never prints secrets.
"""

import sys

import httpx
from sqlalchemy import text

from pdfsum.config import get_settings
from pdfsum.db.engine import make_engine

TIMEOUT = 3.0


def check_postgres() -> str | None:
    engine = make_engine(get_settings().database_url.get_secret_value())
    try:
        with engine.connect() as conn:
            conn.execute(text("select 1"))
    finally:
        engine.dispose()
    return None


def check_ollama() -> str | None:
    s = get_settings()
    r = httpx.get(f"{s.ollama_base_url}/api/tags", timeout=TIMEOUT)
    r.raise_for_status()
    names = {m["name"] for m in r.json().get("models", [])}
    wanted = s.ollama_summary_model
    if wanted not in names and f"{wanted}:latest" not in names:
        return f"model {wanted} is not pulled. Run: ollama pull {wanted}"
    return None


def check_langfuse_health() -> str | None:
    host = get_settings().langfuse_host
    httpx.get(f"{host}/api/public/health", timeout=TIMEOUT).raise_for_status()
    return None


def check_langfuse_keys() -> str | None:
    s = get_settings()
    secret = s.langfuse_secret_key.get_secret_value()
    if not s.langfuse_public_key or not secret:
        return "keys are empty. Sign up at the Langfuse URL, create a project, put the keys in .env"
    r = httpx.get(
        f"{s.langfuse_host}/api/public/projects",
        auth=(s.langfuse_public_key, secret),
        timeout=TIMEOUT,
    )
    if r.status_code != 200:
        return f"Langfuse answered {r.status_code}. Check the two Langfuse keys in .env"
    return None


CHECKS = [
    ("Postgres", check_postgres),
    ("Ollama", check_ollama),
    ("Langfuse health", check_langfuse_health),
    ("Langfuse keys", check_langfuse_keys),
]


def main() -> int:
    failed = False
    for name, check in CHECKS:
        try:
            reason = check()
        except Exception as exc:  # report, never crash
            reason = f"{type(exc).__name__}: {str(exc)[:120]}"
        if reason is None:
            print(f"OK   {name}")
        else:
            failed = True
            print(f"FAIL {name}: {reason}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
