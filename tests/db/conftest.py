from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection
from testcontainers.community.postgres import PostgresContainer

from pdfsum.db.engine import make_engine

ROOT = Path(__file__).resolve().parents[2]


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
def conn(pg_url: str) -> Iterator[Connection]:
    """A connection inside a transaction that is rolled back after the test."""
    engine = make_engine(pg_url)
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            yield connection
        finally:
            transaction.rollback()
    engine.dispose()
