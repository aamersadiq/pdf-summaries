import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Connection, insert, inspect, select, text
from sqlalchemy.exc import IntegrityError
from testcontainers.community.postgres import PostgresContainer

from pdfsum.db.engine import make_engine
from pdfsum.db.schema import documents, metadata

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
TABLES = {"documents", "llm_calls", "eval_runs", "eval_results"}


def _doc(**values: object) -> dict[str, object]:
    base: dict[str, object] = {
        "original_name": "a.pdf",
        "file_path": "input/a.pdf",
        "content_sha256": uuid.uuid4().hex + uuid.uuid4().hex,
    }
    base.update(values)
    return base


def _is_published(conn: Connection, **values: object) -> bool:
    row = conn.execute(
        insert(documents).values(**_doc(**values)).returning(documents.c.is_published)
    ).scalar_one()
    return bool(row)


def test_is_published_generated(conn: Connection) -> None:
    assert _is_published(conn, status="success", review_state="not_needed") is True
    assert _is_published(conn, status="success", review_state="approved") is True
    assert _is_published(conn, status="success", review_state="pending_review") is False
    assert _is_published(conn, status="success", review_state="rejected") is False
    assert _is_published(conn, status="failed", review_state="not_needed") is False


def test_defaults(conn: Connection) -> None:
    row = conn.execute(insert(documents).values(**_doc()).returning(documents)).one()
    assert row.status == "pending"
    assert row.review_state == "not_needed"
    assert row.attempts == 0
    assert row.needs_review is False
    assert row.review_reasons == []
    assert row.total_input_tokens == 0
    assert row.total_output_tokens == 0
    assert row.total_cost_usd == 0
    assert row.created_at is not None
    assert row.asx_announcement_id is None


def test_asx_id_unique(conn: Connection) -> None:
    conn.execute(insert(documents).values(**_doc(asx_announcement_id="02791234")))
    with pytest.raises(IntegrityError):
        conn.execute(insert(documents).values(**_doc(asx_announcement_id="02791234")))


def test_asx_id_may_be_null_many_times(conn: Connection) -> None:
    def null_id_rows() -> int:
        rows = conn.execute(
            select(documents.c.id).where(documents.c.asx_announcement_id.is_(None))
        ).all()
        return len(rows)

    before = null_id_rows()
    conn.execute(insert(documents).values(**_doc()))
    conn.execute(insert(documents).values(**_doc()))
    assert null_id_rows() - before == 2


def test_sha_unique_among_success_only(conn: Connection) -> None:
    sha = "a" * 64
    conn.execute(insert(documents).values(**_doc(content_sha256=sha, status="failed")))
    conn.execute(insert(documents).values(**_doc(content_sha256=sha, status="failed")))
    conn.execute(insert(documents).values(**_doc(content_sha256=sha, status="success")))
    with pytest.raises(IntegrityError):
        conn.execute(insert(documents).values(**_doc(content_sha256=sha, status="success")))


def test_duplicate_of_is_foreign_key(conn: Connection) -> None:
    with pytest.raises(IntegrityError):
        conn.execute(
            insert(documents).values(**_doc(status="duplicate", duplicate_of=uuid.uuid4()))
        )


@pytest.fixture
def fresh_url() -> Iterator[str]:
    """A new empty Postgres, so migrations are tested from nothing."""
    with PostgresContainer("postgres:16", driver=None) as pg:
        yield pg.get_connection_url()


def _config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["url"] = url
    return cfg


def _state(url: str) -> tuple[set[str], set[str]]:
    engine = make_engine(url)
    try:
        with engine.connect() as c:
            tables = set(inspect(c).get_table_names()) - {"alembic_version"}
            enums = set(
                c.execute(text("SELECT typname FROM pg_type WHERE typtype = 'e'")).scalars()
            )
        return tables, enums
    finally:
        engine.dispose()


def test_migration_matches_schema_and_round_trips(fresh_url: str) -> None:
    cfg = _config(fresh_url)
    command.upgrade(cfg, "head")

    tables, enums = _state(fresh_url)
    assert tables == TABLES
    assert enums == {"doc_status", "review_state"}

    engine = make_engine(fresh_url)
    try:
        with engine.connect() as c:
            generated = c.execute(
                text(
                    "SELECT is_generated FROM information_schema.columns "
                    "WHERE table_name = 'documents' AND column_name = 'is_published'"
                )
            ).scalar_one()
            assert generated == "ALWAYS"
            diff = compare_metadata(MigrationContext.configure(c), metadata)
            assert diff == []
    finally:
        engine.dispose()

    command.downgrade(cfg, "base")
    assert _state(fresh_url) == (set(), set())

    command.upgrade(cfg, "head")
    assert _state(fresh_url)[0] == TABLES


def test_rows_held_before_0005_get_the_time_of_their_save(fresh_url: str) -> None:
    """Until then only the save could hold a summary, so ``completed_at`` is the hold time."""
    cfg = _config(fresh_url)
    command.upgrade(cfg, "0004")
    engine = make_engine(fresh_url)
    try:
        with engine.begin() as c:
            for state in ("pending_review", "not_needed", "approved"):
                c.execute(
                    text(
                        "insert into documents (original_name, file_path, content_sha256, status,"
                        " review_state, completed_at) values ('a', 'a', :sha, 'success',"
                        " cast(:s as review_state), '2026-12-24 10:00+00')"
                    ),
                    {"s": state, "sha": uuid.uuid4().hex * 2},
                )
        command.upgrade(cfg, "head")
        with engine.connect() as c:
            rows = c.execute(
                text("select review_state::text, held_at = completed_at from documents")
            ).all()
        assert {state: same for state, same in rows} == {
            "pending_review": True,
            "not_needed": None,
            "approved": None,
        }
    finally:
        engine.dispose()
