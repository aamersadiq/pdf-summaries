import pytest
from sqlalchemy import Connection, text
from tests.db.helpers import rolled_back_connection

from pdfsum.db.engine import make_engine, to_psycopg_url


def test_plain_url_gets_psycopg_driver() -> None:
    assert to_psycopg_url("postgresql://u:p@h:5432/d") == "postgresql+psycopg://u:p@h:5432/d"


def test_url_with_driver_is_left_alone() -> None:
    url = "postgresql+psycopg://u:p@h:5432/d"
    assert to_psycopg_url(url) == url


@pytest.mark.integration
def test_can_connect(pg_url: str) -> None:
    engine = make_engine(pg_url)
    with engine.connect() as c:
        assert c.execute(text("SELECT 1")).scalar_one() == 1
    engine.dispose()


@pytest.mark.integration
def test_rolled_back_connection_leaves_nothing_behind(pg_url: str) -> None:
    with rolled_back_connection(pg_url) as c:
        c.execute(text("CREATE TABLE tmp_rollback (id int)"))
        assert c.execute(text("SELECT to_regclass('tmp_rollback')")).scalar_one() is not None

    engine = make_engine(pg_url)
    with engine.connect() as fresh:
        assert fresh.execute(text("SELECT to_regclass('tmp_rollback')")).scalar_one() is None
    engine.dispose()


@pytest.mark.integration
def test_conn_fixture_works(conn: Connection) -> None:
    assert conn.execute(text("SELECT 1")).scalar_one() == 1
