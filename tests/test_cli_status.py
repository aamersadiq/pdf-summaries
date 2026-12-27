"""`pdfsum status`: what it prints and its exit codes."""

import socket
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy import Engine, insert, text
from sqlalchemy.exc import OperationalError, ProgrammingError, SQLAlchemyError
from tests.pipeline.helpers import doc_row
from typer.testing import CliRunner, Result

from pdfsum import cli
from pdfsum.cli import app
from pdfsum.db import documents as repo
from pdfsum.db.schema import DocStatus, ReviewState, documents, llm_calls
from pdfsum.db.status import LISTED, read_status

pytestmark = pytest.mark.integration

runner = CliRunner()


@pytest.fixture(autouse=True)
def _env(pg_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # so the repo's own .env is not read
    monkeypatch.setenv("DATABASE_URL", pg_url)


def _status(*args: str) -> Result:
    return runner.invoke(app, ["status", *args])


def _ago(interval: str) -> Any:
    return text(f"now() - interval '{interval}'")


def _add(db: Engine, status: DocStatus, name: str = "a.pdf", **values: Any) -> uuid.UUID:
    doc_id = uuid.uuid4()
    with db.begin() as c:
        c.execute(
            insert(documents).values(
                id=doc_id,
                original_name=name,
                file_path=f"/data/{doc_id}_{name}",
                content_sha256=doc_id.hex * 2,
                status=status,
                **values,
            )
        )
    return doc_id


def _held(db: Engine, since: str) -> uuid.UUID:
    return _add(
        db,
        DocStatus.success,
        review_state=ReviewState.pending_review,
        completed_at=_ago(since),
        held_at=_ago(since),
    )


def _line(out: str, start: str) -> str:
    [line] = [x for x in out.splitlines() if x.strip().startswith(start)]
    return line.strip()


def test_status_counts(db: Engine) -> None:
    for status, n in (("pending", 3), ("success", 2), ("duplicate", 1)):
        for _ in range(n):
            _add(db, DocStatus(status))
    result = _status()
    assert result.exit_code == 0, result.output
    counts = {s: _line(result.output, s).split()[-1] for s in DocStatus}
    assert counts == {"pending": "3", "processing": "0", "success": "2", "failed": "0"} | {
        "duplicate": "1"
    }


def test_status_of_an_empty_database(db: Engine) -> None:
    result = _status("--exit-code")
    assert result.exit_code == 0, result.output
    assert all(_line(result.output, s).split()[-1] == "0" for s in DocStatus)
    assert _line(result.output, "Waiting for review") == "Waiting for review: 0"
    assert _line(result.output, "Failed in the last 24 hours") == "Failed in the last 24 hours: 0"


def test_status_exit_code_on_failures(db: Engine) -> None:
    doc_id = _add(
        db,
        DocStatus.failed,
        "BHP_02791234.pdf",
        last_error="llm_transient: http 500:\nbusy",
        completed_at=_ago("1 hour"),
    )
    assert _status().exit_code == 0
    result = _status("--exit-code")
    assert result.exit_code == 1
    assert _line(result.output, str(doc_id)) == (
        f"{doc_id}  BHP_02791234.pdf  llm_transient: http 500: busy"
    )


def test_an_old_failure_is_counted_but_not_reported(db: Engine) -> None:
    doc_id = _add(db, DocStatus.failed, last_error="corrupt", completed_at=_ago("25 hours"))
    result = _status("--exit-code")
    assert result.exit_code == 0, result.output
    assert str(doc_id) not in result.output
    assert _line(result.output, "failed").split()[-1] == "1"


def test_failures_are_listed_newest_first_up_to_a_limit(db: Engine) -> None:
    for n in range(LISTED + 3):
        _add(db, DocStatus.failed, f"doc{n}.pdf", completed_at=_ago(f"{n + 1} minutes"))
    out = _status().output
    listed = [x.split()[1] for x in out.splitlines() if ".pdf" in x]
    assert listed == [f"doc{n}.pdf" for n in range(LISTED)]
    assert _line(out, "and") == "and 3 more"
    assert _line(out, "Failed in the last 24 hours") == f"Failed in the last 24 hours: {LISTED + 3}"


def test_an_old_review_sets_the_exit_code(db: Engine) -> None:
    _held(db, "2 hours")
    _held(db, "30 hours 5 minutes")
    assert _status().exit_code == 0
    result = _status("--exit-code")
    assert result.exit_code == 1
    assert _line(result.output, "Waiting for review") == (
        "Waiting for review: 2 (the oldest for 1 day 6 h)"
    )


def test_a_young_review_does_not(db: Engine) -> None:
    _held(db, "23 hours 10 minutes")
    result = _status("--exit-code")
    assert result.exit_code == 0, result.output
    assert "Waiting for review: 1 (the oldest for 23 h 10 min)" in result.output


def test_a_document_whose_lock_ran_out_is_listed(db: Engine) -> None:
    stuck = _add(db, DocStatus.processing, "stuck.pdf", locked_until=_ago("12 minutes"))
    no_time = _add(db, DocStatus.processing, "no-time.pdf")  # it can be claimed again as well
    working = _add(db, DocStatus.processing, "working.pdf", locked_until=_ago("-12 minutes"))
    result = _status("--exit-code")
    assert result.exit_code == 0
    assert _line(result.output, str(stuck)) == f"{stuck}  stuck.pdf  12 min ago"
    assert _line(result.output, str(no_time)) == f"{no_time}  no-time.pdf  no lock time"
    assert "(the lock has run out): 2" in result.output
    assert str(working) not in result.output


def test_a_failure_is_dated_when_it_happens(db: Engine) -> None:
    """Also one that began long ago: a lock that ran out while no worker was running."""
    old = {"started_at": _ago("3 days"), "created_at": _ago("4 days"), "attempts": 3}
    exhausted = _add(db, DocStatus.processing, locked_until=_ago("2 days"), **old)
    failing = _add(db, DocStatus.processing, locked_until=_ago("-1 hour"), **old)
    with db.begin() as c:
        assert repo.claim_next(c, 900, 3) is None
        repo.record_failed_attempt(c, failing, "llm_permanent: no", 3, True, claimed_attempts=3)
    with db.connect() as c:
        assert {f.id for f in read_status(c).failures} == {exhausted, failing}


def test_an_attempt_that_will_be_tried_again_is_no_failure(db: Engine) -> None:
    doc_id = _add(db, DocStatus.processing, locked_until=_ago("-1 hour"), attempts=1)
    with db.begin() as c:
        repo.record_failed_attempt(c, doc_id, "llm_transient: x", 3, False, claimed_attempts=1)
    row = doc_row(db, doc_id)
    assert (row["status"], row["completed_at"]) == ("pending", None)
    assert _status("--exit-code").exit_code == 0


def test_status_only_reads(db: Engine) -> None:
    with db.connect() as c:
        read_status(c)
        with pytest.raises(SQLAlchemyError, match="read-only"):
            c.execute(text("delete from documents"))


@pytest.mark.parametrize("args", [(), ("--exit-code",)])
def test_status_without_a_database(monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]) -> None:
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    monkeypatch.setenv("DATABASE_URL", f"postgresql://pdfsum:hunter2@127.0.0.1:{port}/pdfsum")
    result = _status(*args)
    assert result.exit_code == 2
    assert result.stdout == ""
    assert len(result.stderr.strip().splitlines()) == 1
    assert "cannot be reached" in result.stderr
    for secret in ("hunter2", "postgresql://", "Traceback", str(port)):
        assert secret not in result.output


def _one_line(result: Result) -> str:
    assert result.exit_code == 2 and result.stdout == ""
    assert "hunter2" not in result.output and "Traceback" not in result.output
    (line,) = result.stderr.strip().splitlines()
    return line


def test_status_with_an_unusable_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://pdfsum:hunter2@host:port/pdfsum")
    assert "DATABASE_URL is not a usable address" in _one_line(_status())


def test_status_with_a_wrong_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_TIMEOUT_SECONDS", "hunter2")
    line = _one_line(_status())
    assert "settings are not valid" in line and "DATABASE_TIMEOUT_SECONDS" in line
    assert "database cannot" not in line


@pytest.mark.parametrize(
    ("error", "words"),
    [
        (psycopg.errors.UndefinedTable, "not migrated"),
        (psycopg.errors.UndefinedColumn, "not migrated"),
        (psycopg.errors.InsufficientPrivilege, "refused to answer (InsufficientPrivilege)"),
        (psycopg.errors.QueryCanceled, "did not answer in time (QueryCanceled)"),
        (psycopg.errors.LockNotAvailable, "did not answer in time (LockNotAvailable)"),
        (psycopg.errors.ConnectionTimeout, "cannot be reached (ConnectionTimeout)"),
    ],
)
def test_status_says_what_went_wrong(
    db: Engine, monkeypatch: pytest.MonkeyPatch, error: type[psycopg.Error], words: str
) -> None:
    kind = ProgrammingError if issubclass(error, psycopg.ProgrammingError) else OperationalError

    def fail(_conn: Any) -> Any:
        raise kind("select 'hunter2'", {}, error("hunter2"))

    monkeypatch.setattr(cli, "read_status", fail)
    assert words in _one_line(_status())


def test_documents_held_up_by_the_provider_are_shown_with_the_reason(db: Engine) -> None:
    _add(db, DocStatus.pending, "new.pdf")
    busy = _add(db, DocStatus.pending, "busy.pdf", last_error="llm_busy: http_529: overloaded")
    result = _status("--exit-code")
    assert result.exit_code == 0, result.output  # it goes on by itself
    assert _line(result.output, "Waiting for the model") == "Waiting for the model provider: 1"
    assert _line(result.output, str(busy)) == f"{busy}  busy.pdf  llm_busy: http_529: overloaded"
    assert "cannot be used" not in result.output

    held = _add(db, DocStatus.pending, "a.pdf", last_error="llm_unavailable: http_401: bad key")
    result = _status("--exit-code")
    assert result.exit_code == 1
    assert _line(result.output, "Waiting for the model") == "Waiting for the model provider: 2"
    assert _line(result.output, str(held)).endswith("llm_unavailable: http_401: bad key")
    assert "The provider cannot be used, so no document is summarised." in result.output


# --- the spend on Claude ---


def _spend(db: Engine, usd: str) -> None:
    doc_id = _add(db, DocStatus.success)
    with db.begin() as c:
        c.execute(
            insert(llm_calls).values(
                id=uuid.uuid4(),
                document_id=doc_id,
                kind="single",
                model="m",
                outcome="ok",
                cost_usd=Decimal(usd),
            )
        )


def test_status_shows_the_spend_and_its_limits(db: Engine) -> None:
    _spend(db, "1.2345")
    result = _status("--exit-code")
    assert result.exit_code == 0, result.output
    assert _line(result.output, "Spent on live work") == (
        "Spent on live work: US$1.23 of US$5.00 today, US$1.23 of US$50.00 this month (Sydney time)"
    )
    assert "limit is reached" not in result.output


@pytest.mark.parametrize(
    ("usd", "words"),
    [("5", "The daily spending limit is reached"), ("50", "The monthly spending limit is reached")],
)
def test_status_says_when_a_limit_is_reached(
    db: Engine, monkeypatch: pytest.MonkeyPatch, usd: str, words: str
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    _spend(db, usd)
    assert _status().exit_code == 0
    result = _status("--exit-code")
    assert result.exit_code == 1
    assert words in result.output


def test_a_reached_limit_does_not_matter_to_a_free_model(db: Engine) -> None:
    _spend(db, "50")  # LLM_PROVIDER is ollama by default
    result = _status("--exit-code")
    assert result.exit_code == 0 and "limit is reached" not in result.output
