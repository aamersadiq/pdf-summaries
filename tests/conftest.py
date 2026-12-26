import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from testcontainers.community.postgres import PostgresContainer

from pdfsum.config import Settings, get_settings
from pdfsum.db.engine import make_engine

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _no_real_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    """No keys means no tracing, whatever the shell, the container or a .env file says.

    A test that wants a tracer passes its own settings (the live test reads .env itself).
    """
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "")


@pytest.fixture(autouse=True)
def _no_tracing_call_left_running() -> Iterator[None]:
    """The tracer leaves a call that hangs behind in a thread. When it ends, it logs, and that
    line would land in the log another test is reading. Use ``tests.tracing.helpers.hanging``."""
    yield
    deadline = time.monotonic() + 2
    left = [t for t in threading.enumerate() if t.name.startswith("langfuse-")]
    for thread in left:
        thread.join(max(deadline - time.monotonic(), 0))
    assert not [t.name for t in left if t.is_alive()]


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
    """A throwaway Postgres 16 with migrations applied to head."""
    with PostgresContainer("postgres:16", driver=None) as pg:
        url = pg.get_connection_url()
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "migrations"))
        cfg.attributes["url"] = url
        command.upgrade(cfg, "head")
        yield url


@pytest.fixture
def db(pg_url: str) -> Iterator[Engine]:
    """An engine on an empty ``documents`` table (rows are committed, as in production)."""
    eng = make_engine(pg_url)
    with eng.begin() as c:
        c.execute(text("TRUNCATE documents CASCADE"))
    yield eng
    # Leave nothing behind for the tests that share this database (CASCADE also clears
    # llm_calls; eval_results has a foreign key to documents too).
    with eng.begin() as c:
        c.execute(text("TRUNCATE documents CASCADE"))
    eng.dispose()


@pytest.fixture
def folders(tmp_path: Path) -> Settings:
    """Settings with real, empty folders, a zero stability wait and the fake summariser."""
    settings = Settings(
        _env_file=None,
        input_dir=tmp_path / "input",
        processed_dir=tmp_path / "processed",
        failed_dir=tmp_path / "failed",
        file_stable_seconds=0,
        llm_provider="fake",
        heartbeat_file=tmp_path / "heartbeat",  # never the real /tmp one
    )
    for folder in (settings.input_dir, settings.processed_dir, settings.failed_dir):
        folder.mkdir(parents=True)
    return settings
