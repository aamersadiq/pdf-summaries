import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Connection, Engine, Row, select, text
from sqlalchemy.engine import RowMapping

from pdfsum.config import Settings
from pdfsum.db.engine import make_engine
from pdfsum.db.schema import documents
from pdfsum.pipeline import register as register_module
from pdfsum.pipeline.files import sha256_file
from pdfsum.pipeline.register import RegisterOutcome, register_file

pytestmark = pytest.mark.integration

ID_A = "02791234"
ID_B = "02795678"


@pytest.fixture
def engine(pg_url: str) -> Iterator[Engine]:
    eng = make_engine(pg_url)
    with eng.begin() as c:
        c.execute(text("TRUNCATE documents CASCADE"))
    yield eng
    eng.dispose()


@pytest.fixture
def conn(engine: Engine) -> Iterator[Connection]:
    """A connection with no transaction open (register commits its own)."""
    with engine.connect() as c:
        yield c


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        input_dir=tmp_path / "input",
        processed_dir=tmp_path / "processed",
        failed_dir=tmp_path / "failed",
    )


def drop(settings: Settings, name: str, content: bytes) -> Path:
    settings.input_dir.mkdir(parents=True, exist_ok=True)
    path = settings.input_dir / name
    path.write_bytes(content)
    return path


def row(engine: Engine, document_id: UUID) -> RowMapping:
    with engine.connect() as c:
        return c.execute(select(documents).where(documents.c.id == document_id)).mappings().one()


def count(engine: Engine) -> int:
    with engine.connect() as c:
        return len(c.execute(select(documents.c.id)).all())


def test_new_file_inserts_pending(engine: Engine, conn: Connection, settings: Settings) -> None:
    path = drop(settings, f"BHP_{ID_A}.pdf", b"one")
    outcome, doc_id = register_file(conn, path, settings)
    assert outcome is RegisterOutcome.NEW
    r = row(engine, doc_id)
    assert r["status"] == "pending"
    assert r["asx_announcement_id"] == ID_A
    assert r["file_path"] == str(path)
    assert r["content_sha256"] == sha256_file(path)
    assert path.exists()  # stays in input/ until it is claimed


def test_same_content_as_success_is_duplicate_and_moved(
    engine: Engine, conn: Connection, settings: Settings
) -> None:
    _, first = register_file(conn, drop(settings, f"a_{ID_A}.pdf", b"one"), settings)
    with engine.begin() as c:
        c.execute(text("UPDATE documents SET status='success'"))
    path = drop(settings, f"b_{ID_B}.pdf", b"one")
    outcome, dup = register_file(conn, path, settings)
    assert outcome is RegisterOutcome.DUPLICATE
    r = row(engine, dup)
    assert r["status"] == "duplicate"
    assert r["duplicate_of"] == first
    assert r["asx_announcement_id"] == ID_B  # so the website finds the summary under it
    target = settings.processed_dir / f"{dup}_b_{ID_B}.pdf"
    assert r["file_path"] == str(target)
    assert target.exists()
    assert not path.exists()


def test_same_content_as_pending_is_duplicate(
    engine: Engine, conn: Connection, settings: Settings
) -> None:
    _, first = register_file(conn, drop(settings, f"a_{ID_A}.pdf", b"one"), settings)
    outcome, dup = register_file(conn, drop(settings, f"b_{ID_B}.pdf", b"one"), settings)
    assert outcome is RegisterOutcome.DUPLICATE
    assert row(engine, dup)["duplicate_of"] == first


def _states(engine: Engine) -> list[tuple[str, str | None]]:
    with engine.connect() as c:
        rows = c.execute(
            select(documents.c.status, documents.c.asx_announcement_id).order_by(
                documents.c.created_at
            )
        )
        return [(str(r.status), r.asx_announcement_id) for r in rows]


def test_a_duplicate_stores_no_id_that_another_row_holds(
    engine: Engine, conn: Connection, settings: Settings
) -> None:
    names = (f"a_{ID_A}.pdf", f"a_{ID_A}.pdf", f"b_{ID_B}.pdf", f"b_{ID_B}.pdf")
    register_file(conn, drop(settings, "x_" + names[0], b"one"), settings)
    for name in names[1:]:
        outcome, _ = register_file(conn, drop(settings, name, b"one"), settings)
        assert outcome is RegisterOutcome.DUPLICATE
    assert _states(engine) == [
        ("pending", ID_A),
        ("duplicate", None),  # the original has it
        ("duplicate", ID_B),
        ("duplicate", None),  # the first duplicate has it
    ]
    outcome, _ = register_file(conn, drop(settings, f"c_{ID_B}.pdf", b"other"), settings)
    assert outcome is RegisterOutcome.ID_CONFLICT


@pytest.mark.parametrize("original_id", [ID_A, None])
def test_a_redrop_of_a_duplicate_retries_its_failed_original(
    engine: Engine, conn: Connection, settings: Settings, original_id: str | None
) -> None:
    """The ID leads to the duplicate, but the document to do again is the original."""
    _, first = register_file(conn, drop(settings, f"a_{ID_A}.pdf", b"one"), settings)
    register_file(conn, drop(settings, f"b_{ID_B}.pdf", b"one"), settings)
    with engine.begin() as c:
        c.execute(
            text("UPDATE documents SET status='failed', asx_announcement_id=:i WHERE id=:d"),
            {"i": original_id, "d": first},
        )
    outcome, doc_id = register_file(conn, drop(settings, f"b_{ID_B}.pdf", b"one"), settings)
    assert (outcome, doc_id) == (RegisterOutcome.RETRY_RESET, first)
    assert _states(engine) == (
        [("pending", ID_A), ("duplicate", ID_B)]
        if original_id
        else [("pending", ID_B), ("duplicate", None)]
    )


def test_same_content_as_failed_resets_row(
    engine: Engine, conn: Connection, settings: Settings
) -> None:
    _, doc_id = register_file(conn, drop(settings, f"a_{ID_A}.pdf", b"one"), settings)
    old = settings.failed_dir / f"{doc_id}_a_{ID_A}.pdf"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"one")
    with engine.begin() as c:
        c.execute(
            text(
                "UPDATE documents SET status='failed', attempts=3, last_error='boom', file_path=:p"
            ),
            {"p": str(old)},
        )
    path = drop(settings, f"a_{ID_A}.pdf", b"one")
    outcome, again = register_file(conn, path, settings)
    assert outcome is RegisterOutcome.RETRY_RESET
    assert again == doc_id
    r = row(engine, doc_id)
    assert (r["status"], r["attempts"], r["last_error"]) == ("pending", 0, None)
    assert r["file_path"] == str(path)
    assert path.exists()
    assert not old.exists()
    assert count(engine) == 1


def test_same_id_different_content_fails_conflict(
    engine: Engine, conn: Connection, settings: Settings
) -> None:
    _, first = register_file(conn, drop(settings, f"a_{ID_A}.pdf", b"one"), settings)
    with engine.begin() as c:
        c.execute(text("UPDATE documents SET status='success', summary_markdown='keep me'"))
    path = drop(settings, f"b_{ID_A}.pdf", b"different")
    outcome, bad = register_file(conn, path, settings)
    assert outcome is RegisterOutcome.ID_CONFLICT
    r = row(engine, bad)
    assert r["status"] == "failed"
    assert r["asx_announcement_id"] is None
    assert r["last_error"] == f"announcement_id_conflict: {ID_A}"
    assert (settings.failed_dir / f"{bad}_b_{ID_A}.pdf").exists()
    assert not path.exists()
    original = row(engine, first)
    assert (original["status"], original["summary_markdown"]) == ("success", "keep me")
    assert original["asx_announcement_id"] == ID_A


@pytest.mark.parametrize(
    ("name", "outcome", "reason"),
    [
        ("report.pdf", RegisterOutcome.NO_ID, "no_announcement_id"),
        ("BHP_20261221_02791234.pdf", RegisterOutcome.AMBIGUOUS_ID, "ambiguous_announcement_id"),
    ],
)
def test_no_or_ambiguous_id_goes_to_failed(
    engine: Engine,
    conn: Connection,
    settings: Settings,
    name: str,
    outcome: RegisterOutcome,
    reason: str,
) -> None:
    path = drop(settings, name, b"one")
    got, doc_id = register_file(conn, path, settings)
    assert got is outcome
    r = row(engine, doc_id)
    assert (r["status"], r["asx_announcement_id"], r["last_error"]) == ("failed", None, reason)
    target = settings.failed_dir / f"{doc_id}_{name}"
    assert r["file_path"] == str(target)
    assert target.exists()
    assert not path.exists()


def test_two_no_id_files_each_get_a_row(
    engine: Engine, conn: Connection, settings: Settings
) -> None:
    register_file(conn, drop(settings, "a.pdf", b"one"), settings)
    register_file(conn, drop(settings, "a.pdf", b"one"), settings)
    assert count(engine) == 2


def test_failed_move_restores_file_path(
    engine: Engine, conn: Connection, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any) -> Path:
        raise PermissionError("nope")

    monkeypatch.setattr(register_module, "move_into", boom)
    path = drop(settings, "report.pdf", b"one")
    with pytest.raises(PermissionError):
        register_file(conn, path, settings)
    with engine.connect() as c:
        r: Row[Any] = c.execute(select(documents)).one()
    assert r.file_path == str(path)
    assert path.exists()


@pytest.mark.parametrize(("id_a", "id_b"), [(ID_A, ID_A), (ID_A, ID_B)])
def test_two_workers_same_content_one_new_one_duplicate(
    engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch, id_a: str, id_b: str
) -> None:
    a = drop(settings, f"a_{id_a}.pdf", b"one")
    b = drop(settings, f"b_{id_b}.pdf", b"one")
    barrier = threading.Barrier(2, timeout=20)
    real = sha256_file

    def synced(path: Path) -> str:
        sha = real(path)
        barrier.wait()  # both workers start deciding at the same moment
        return sha

    monkeypatch.setattr(register_module, "sha256_file", synced)
    results: list[RegisterOutcome] = []
    errors: list[BaseException] = []

    def work(path: Path) -> None:
        try:
            with engine.connect() as c:
                results.append(register_file(c, path, settings)[0])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(p,)) for p in (a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors
    assert sorted(results) == [RegisterOutcome.DUPLICATE, RegisterOutcome.NEW]
    assert count(engine) == 2


def test_registering_the_same_path_twice_is_a_no_op(
    engine: Engine, conn: Connection, settings: Settings
) -> None:
    path = drop(settings, f"a_{ID_A}.pdf", b"one")
    _, doc_id = register_file(conn, path, settings)
    outcome, again = register_file(conn, path, settings)
    assert outcome is RegisterOutcome.ALREADY_REGISTERED
    assert again == doc_id
    assert count(engine) == 1
    assert path.exists()
    assert row(engine, doc_id)["status"] == "pending"


def test_duplicate_of_points_at_success_row_not_newer_pending(
    engine: Engine, conn: Connection, settings: Settings
) -> None:
    _, success_id = register_file(conn, drop(settings, f"a_{ID_A}.pdf", b"one"), settings)
    with engine.begin() as c:
        c.execute(text("UPDATE documents SET status='success'"))
        c.execute(
            text(
                "INSERT INTO documents (original_name, file_path, content_sha256, status)"
                " SELECT 'p.pdf', 'input/p.pdf', content_sha256, 'pending' FROM documents"
            )
        )
    outcome, dup = register_file(conn, drop(settings, f"b_{ID_B}.pdf", b"one"), settings)
    assert outcome is RegisterOutcome.DUPLICATE
    assert row(engine, dup)["duplicate_of"] == success_id
