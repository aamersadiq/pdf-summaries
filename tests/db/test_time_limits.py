"""No database call waits for ever (``db/engine.py``)."""

import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError, OperationalError
from structlog.testing import capture_logs
from tests.db.frozen import freezable
from tests.pipeline.helpers import events

from pdfsum.config import Settings
from pdfsum.db import engine as engine_module
from pdfsum.db.engine import make_engine
from pdfsum.limits import DATABASE_TIMEOUT_SECONDS
from pdfsum.pipeline.worker import Worker, fake_summarise

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def _engine(url: str, seconds: float) -> Iterator[Engine]:
    engine = make_engine(url, timeout_seconds=seconds)
    try:
        yield engine
    finally:
        engine.dispose()


def test_the_server_ends_a_long_statement(pg_url: str) -> None:
    with _engine(pg_url, 0.2) as engine:
        started = time.monotonic()
        with pytest.raises(OperationalError, match="statement timeout"), engine.connect() as c:
            c.execute(text("select pg_sleep(10)"))
        assert time.monotonic() - started < 2
        with engine.connect() as c:
            assert c.execute(text("select 1")).scalar_one() == 1


def test_a_lock_that_is_never_freed_is_not_waited_for(db: Engine, pg_url: str) -> None:
    with db.begin() as holder, _engine(pg_url, 0.4) as engine:
        holder.execute(text("lock table documents"))
        with pytest.raises(OperationalError, match="lock timeout"), engine.begin() as c:
            c.execute(text("update documents set attempts = 0"))


def test_the_default_limits(pg_url: str) -> None:
    """The defaults are far above what the pipeline's own locks take."""
    with _engine(pg_url, DATABASE_TIMEOUT_SECONDS) as engine, engine.connect() as c:
        shown = {
            name: c.execute(text(f"show {name}")).scalar_one()
            for name in ("statement_timeout", "lock_timeout")
        }
    assert shown == {"statement_timeout": "10s", "lock_timeout": "8s"}


@pytest.mark.parametrize("step", ["statement", "commit", "checkout"])
def test_a_frozen_database_is_given_up(
    pg_url: str, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """It accepts everything and never answers, so its own time limit does not work either."""
    monkeypatch.setattr(engine_module, "ANSWER_MARGIN_SECONDS", 0.2)
    monkeypatch.setattr(engine_module, "CONNECT_SECONDS", 1)
    with freezable(pg_url) as proxy, _engine(proxy.url, 0.2) as engine:
        with engine.connect() as c:
            c.execute(text("select 1"))
        started = time.monotonic()
        with pytest.raises(OperationalError):
            if step == "checkout":
                proxy.frozen.set()
            with engine.begin() as c:
                if step == "commit":
                    c.execute(text("select 1"))
                proxy.frozen.set()
                if step == "statement":
                    c.execute(text("select 1"))
        assert time.monotonic() - started < 4
        proxy.frozen.clear()
        with engine.connect() as c:  # a new connection, not the broken one
            assert c.execute(text("select 1")).scalar_one() == 1


@pytest.mark.parametrize("step", ["statement", "commit"])
def test_no_answer_has_its_own_error(
    pg_url: str, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    monkeypatch.setattr(engine_module, "ANSWER_MARGIN_SECONDS", 0.2)
    with freezable(pg_url) as proxy, _engine(proxy.url, 0.2) as engine:
        with pytest.raises(OperationalError, match="gave no answer within 0.4 s") as info:
            with engine.begin() as c:
                c.execute(text("select 1"))
                proxy.frozen.set()
                if step == "statement":
                    c.execute(text("select 1"))
        assert type(info.value.orig) is psycopg.errors.ConnectionTimeout


def test_other_errors_keep_their_type_and_connection(pg_url: str) -> None:
    with _engine(pg_url, 0.2) as engine, engine.connect() as c:
        c.execute(text("create temp table t (a int unique)"))
        c.execute(text("insert into t values (1)"))
        c.commit()
        with pytest.raises(IntegrityError) as unique:
            c.execute(text("insert into t values (1)"))
        c.rollback()
        with pytest.raises(OperationalError) as slow:
            c.execute(text("select pg_sleep(1)"))
        c.rollback()
        assert c.execute(text("select a from t")).scalar_one() == 1  # the same connection
    assert type(unique.value.orig) is psycopg.errors.UniqueViolation
    assert type(slow.value.orig) is psycopg.errors.QueryCanceled


def test_only_public_names_of_the_driver_are_used() -> None:
    assert engine_module.__file__ is not None
    assert "errors._" not in Path(engine_module.__file__).read_text(encoding="utf-8")


def test_a_server_that_never_greets_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine_module, "CONNECT_SECONDS", 1)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        port = silent.getsockname()[1]
        with _engine(f"postgresql://u:p@127.0.0.1:{port}/d", 0.2) as engine:
            started = time.monotonic()
            with pytest.raises(OperationalError):
                engine.connect()
            assert time.monotonic() - started < 4


def test_the_tcp_limits_are_set(pg_url: str) -> None:
    with _engine(pg_url, 10) as engine, engine.connect() as c:
        driver = c.connection.driver_connection
        assert driver is not None
        used = driver.info.get_parameters()
    assert used["keepalives_idle"] == "5" and used["keepalives_count"] == "3"
    assert used["tcp_user_timeout"] == "12000"


def test_migrations_have_no_statement_limit(pg_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """They may have to rewrite a large table."""
    seen: list[str] = []
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["url"] = pg_url

    from alembic.runtime.environment import EnvironmentContext

    run = EnvironmentContext.run_migrations

    def spy(self: EnvironmentContext, **kw: object) -> None:
        bind = self.get_context().bind
        assert bind is not None
        seen.append(bind.execute(text("show statement_timeout")).scalar_one())
        run(self, **kw)

    monkeypatch.setattr(EnvironmentContext, "run_migrations", spy)
    command.upgrade(cfg, "head")
    assert seen == ["0"]


def test_the_worker_goes_on_after_a_statement_over_the_limit(
    db: Engine, pg_url: str, folders: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders.poll_interval_seconds = 0
    with _engine(pg_url, 0.2) as engine:
        worker = Worker(folders, engine, fake_summarise)
        tick, ticks = worker.tick, 0

        def slow_then_fine() -> int:
            nonlocal ticks
            ticks += 1
            if ticks == 1:
                with engine.connect() as c:
                    c.execute(text("select pg_sleep(10)"))
            done = tick()
            worker.stop.set()
            return done

        monkeypatch.setattr(worker, "tick", slow_then_fine)
        with capture_logs() as logs:
            worker.run_forever(worker.stop)
    assert ticks == 2 and len(events(logs, "tick_failed")) == 1
