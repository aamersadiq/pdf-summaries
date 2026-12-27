"""`pdfsum review ...` and the rerun path through the worker."""

import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, text
from tests.fixtures.pdfs import make_text_pdf
from tests.pipeline.helpers import all_rows, names
from typer.testing import CliRunner

from pdfsum.checks.checks import load_denylist
from pdfsum.cli import app
from pdfsum.config import Settings
from pdfsum.llm.base import LLMResult, PermanentLLMError, Usage
from pdfsum.llm.costs import load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pipeline.worker import LLMSummariser, Worker, fake_summarise
from pdfsum.review.service import apply_decision
from pdfsum.summarise.schema import Summary
from pdfsum.tracing import langfuse_tracer
from pdfsum.tracing.tracer import NoopTracer, Tracer

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
MODEL = "claude-sonnet-5-5"
SOURCE = "Revenue was $5m. Profit was $1m. No dividend."
BAD = ["Revenue was $99m.", "Profit was $1m.", "No dividend."]
runner = CliRunner()


@pytest.fixture
def cli_env(
    pg_url: str, db: Engine, folders: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Settings:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", pg_url)
    folders.prompts_dir = ROOT / "prompts"
    return folders


def _result(points: list[str]) -> LLMResult[Summary]:
    summary = Summary(
        headline="ABC half-year result",
        announcement_type="results",
        key_points=points,
        key_figures=[],
        sections=[],
        is_scanned_or_unreadable=False,
    )
    return LLMResult(
        parsed=summary,
        raw="{}",
        usage=Usage(10, 5, 0),
        latency_ms=1,
        model=MODEL,
        provider="anthropic",
        request_id="r",
    )


def _worker(settings: Settings, db: Engine, client: FakeLLMClient) -> Worker:
    prices = load_prices(ROOT / "config" / "prices.yaml")
    deny = load_denylist(ROOT / "config" / "tone_denylist.txt")
    return Worker(settings, db, LLMSummariser(settings, client, MODEL, prices, deny))


def _hold_one(settings: Settings, db: Engine, client: FakeLLMClient) -> tuple[Worker, UUID]:
    make_text_pdf(settings.input_dir / "BHP_02791234.pdf", [SOURCE])
    worker = _worker(settings, db, client)
    worker.tick()
    assert worker.tick() == 1
    (row,) = all_rows(db)
    assert row["review_state"] == "pending_review"
    return worker, row["id"]


def _code(doc_id: UUID | str) -> str:
    """The code as a person reads it: from `review show`."""
    out = runner.invoke(app, ["review", "show", str(doc_id)])
    found = re.search(r"--code ([0-9a-f]{8})", out.output)
    assert found, out.output
    return found.group(1)


def test_cli_review_list_shows_reasons(db: Engine, cli_env: Settings) -> None:
    _, doc_id = _hold_one(cli_env, db, FakeLLMClient([_result(BAD)]))

    result = runner.invoke(app, ["review", "list"])

    assert result.exit_code == 0, result.output
    assert str(doc_id) in result.output
    assert "BHP_02791234.pdf" in result.output
    assert "numbers" in result.output


def test_cli_review_show_prints_summary_reasons_and_checks(db: Engine, cli_env: Settings) -> None:
    _, doc_id = _hold_one(cli_env, db, FakeLLMClient([_result(BAD)]))

    result = runner.invoke(app, ["review", "show", str(doc_id)])

    assert result.exit_code == 0, result.output
    assert "ABC half-year result" in result.output and "$99m" in result.output
    assert "numbers" in result.output and "fail" in result.output


def test_cli_approve_publishes_then_second_decision_exits_non_zero(
    db: Engine, cli_env: Settings
) -> None:
    _, doc_id = _hold_one(cli_env, db, FakeLLMClient([_result(BAD)]))

    code = _code(doc_id)
    ok = runner.invoke(
        app,
        ["review", "approve", str(doc_id), "--code", code, "--note", "fine", "--by", "ann"],
    )
    again = runner.invoke(app, ["review", "reject", str(doc_id)])

    assert ok.exit_code == 0, ok.output
    (row,) = all_rows(db)
    assert row["is_published"] is True
    assert (row["reviewed_by"], row["review_note"]) == ("ann", "fine")
    assert again.exit_code == 1 and "pending_review" in again.output


def test_cli_reject_and_unknown_id(db: Engine, cli_env: Settings) -> None:
    _, doc_id = _hold_one(cli_env, db, FakeLLMClient([_result(BAD)]))
    assert runner.invoke(app, ["review", "reject", str(doc_id)]).exit_code == 0
    assert all_rows(db)[0]["review_state"] == "rejected"
    missing = runner.invoke(app, ["review", "approve", "0" * 32, "--code", "x"])
    assert missing.exit_code == 1 and "No document" in missing.output


def test_approve_needs_the_code_of_the_summary_held_now(db: Engine, cli_env: Settings) -> None:
    """R68: shown, summarised again, held again. The old code must not publish the new one."""
    worker, doc_id = _hold_one(cli_env, db, FakeLLMClient([_result(BAD), _result(BAD)]))
    old = _code(doc_id)
    without = runner.invoke(app, ["review", "approve", str(doc_id)])
    assert without.exit_code != 0 and "review show" in without.output

    assert runner.invoke(app, ["review", "rerun", str(doc_id), "--code", old]).exit_code == 0
    assert worker.tick() == 1
    assert all_rows(db)[0]["langfuse_trace_id"] is None  # works without a trace
    for decision in ("approve", "reject", "rerun"):
        out = runner.invoke(app, ["review", decision, str(doc_id), "--code", old])
        assert out.exit_code == 1 and "another summary" in out.output
    assert all_rows(db)[0]["review_state"] == "pending_review"

    new = _code(doc_id)
    assert new != old
    out = runner.invoke(app, ["review", "approve", str(doc_id), "--code", f" {new.upper()} "])
    assert out.exit_code == 0, out.output
    assert all_rows(db)[0]["is_published"] is True


def test_rerun_resets_to_pending_and_reprocesses_from_processed_dir(
    db: Engine, cli_env: Settings
) -> None:
    good = ["Revenue was $5m.", "Profit was $1m.", "No dividend."]
    worker, doc_id = _hold_one(cli_env, db, FakeLLMClient([_result(BAD), _result(good)]))
    in_processed = names(cli_env.processed_dir)

    result = runner.invoke(app, ["review", "rerun", str(doc_id), "--by", "ann"])
    assert result.exit_code == 0, result.output
    assert all_rows(db)[0]["status"] == "pending"

    assert worker.tick() == 1

    (row,) = all_rows(db)
    assert row["status"] == "success" and row["is_published"] is True
    assert row["summary_json"]["key_points"] == good
    assert names(cli_env.processed_dir) == in_processed  # re-read in place, not moved again


def test_rerun_clears_reviewer_fields_but_keeps_score_id(db: Engine, cli_env: Settings) -> None:
    good = ["Revenue was $5m.", "Profit was $1m.", "No dividend."]
    worker, doc_id = _hold_one(cli_env, db, FakeLLMClient([_result(BAD), _result(good)]))
    with db.begin() as c:
        assert apply_decision(c, doc_id, "rerun", "ann", "again", "score-1", datetime.now(UTC))

    assert worker.tick() == 1

    (row,) = all_rows(db)
    assert row["review_state"] == "not_needed" and row["is_published"] is True
    assert (row["reviewed_by"], row["review_note"], row["reviewed_at"]) == (None, None, None)
    assert row["review_decision_score_id"] == "score-1"


def test_approving_fake_output_is_refused_with_a_reason(db: Engine, cli_env: Settings) -> None:
    make_text_pdf(cli_env.input_dir / "BHP_02791234.pdf", [SOURCE])
    worker = Worker(cli_env, db, fake_summarise)
    worker.tick()
    assert worker.tick() == 1
    doc_id = str(all_rows(db)[0]["id"])
    out = runner.invoke(app, ["review", "approve", doc_id, "--code", _code(doc_id)])
    assert out.exit_code == 1 and "fake" in out.output and "never published" in out.output
    assert all_rows(db)[0]["is_published"] is False
    assert runner.invoke(app, ["review", "rerun", doc_id]).exit_code == 0


class _Scores(NoopTracer):
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.seen: list[dict[str, Any]] = []
        self.closed = False

    def score(self, **kw: Any) -> None:
        self.seen.append(kw)
        if self.fail:
            raise RuntimeError("langfuse is down")

    def shutdown(self) -> None:
        self.closed = True


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("decision", ["approve", "reject", "rerun"])
def test_cli_decision_posts_score(
    db: Engine, cli_env: Settings, monkeypatch: pytest.MonkeyPatch, decision: str, fail: bool
) -> None:
    _, doc_id = _hold_one(cli_env, db, FakeLLMClient([_result(BAD)]))
    tracer = _Scores(fail)

    def make(_settings: Settings) -> Tracer:
        assert all_rows(db)[0]["review_state"] != "pending_review"  # committed already
        return tracer

    monkeypatch.setattr(langfuse_tracer, "make_tracer", make)
    command = ["review", decision, str(doc_id), "--note", "why", "--code", _code(doc_id)]
    with db.begin() as c:
        c.execute(text("update documents set langfuse_trace_id = 'trace'"))

    out = runner.invoke(app, command)

    assert out.exit_code == 0, out.output
    (sent,) = tracer.seen
    assert sent == {
        "trace_id": "trace",
        "name": "review_decision",
        "value": decision,
        "comment": "why",
    }
    assert tracer.closed
    assert runner.invoke(app, command).exit_code == 1  # not applied, so nothing is posted
    assert len(tracer.seen) == 1


def test_show_keeps_the_checks_of_the_old_summary_after_a_failed_rerun(
    db: Engine, cli_env: Settings
) -> None:
    """The row still holds the old summary; ``completed_at`` is the time of the failure."""
    client = FakeLLMClient([_result(BAD), PermanentLLMError("refusal")])
    worker, doc_id = _hold_one(cli_env, db, client)
    assert runner.invoke(app, ["review", "rerun", str(doc_id)]).exit_code == 0
    worker.tick()
    assert all_rows(db)[0]["status"] == "failed"
    checks = runner.invoke(app, ["review", "show", str(doc_id)]).output.split("Latest checks:")[1]
    assert "numbers: fail" in checks


@pytest.mark.parametrize("command", ["approve", "reject", "rerun"])
def test_a_user_without_a_name_is_asked_for_one(
    command: str, cli_env: Settings, db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a container under a user id that the image does not know (APP_UID)."""

    def nobody() -> str:
        raise KeyError("getpwuid(): uid not found: 12345")

    monkeypatch.setattr("getpass.getuser", nobody)
    result = runner.invoke(app, ["review", command, str(uuid4()), "--code", "abc"])
    assert result.exit_code == 1 and "--by <name>" in result.output
    assert not isinstance(result.exception, KeyError)


# --- takedown ---


def _publish_one(settings: Settings, db: Engine) -> UUID:
    make_text_pdf(settings.input_dir / "BHP_02791234.pdf", [SOURCE])
    good = ["Revenue was $5m.", "Profit was $1m.", "No dividend."]
    worker = _worker(settings, db, FakeLLMClient([_result(good)]))
    worker.tick()
    assert worker.tick() == 1
    (row,) = all_rows(db)
    assert row["is_published"] is True
    return UUID(str(row["id"]))


def _takedown(document: object, *more: str) -> Any:
    return runner.invoke(app, ["review", "takedown", str(document), *more])


@pytest.mark.parametrize("by_asx_id", [True, False])
def test_cli_takedown_then_approve_publishes_it_again(
    db: Engine, cli_env: Settings, by_asx_id: bool
) -> None:
    doc_id = _publish_one(cli_env, db)
    out = _takedown(
        "02791234" if by_asx_id else doc_id, "--reason", "The profit is wrong", "--by", "Ann"
    )
    assert out.exit_code == 0, out.output
    assert f"{doc_id}: taken down by Ann. It is no longer published." in out.output
    assert "BHP_02791234.pdf" in out.output
    assert all_rows(db)[0]["is_published"] is False
    assert "taken_down" in runner.invoke(app, ["review", "list"]).output
    shown = runner.invoke(app, ["review", "show", str(doc_id)]).output
    assert shown.count("taken_down: Ann: The profit is wrong") == 1

    again = _takedown(doc_id, "--reason", "x", "--by", "Ann")
    assert again.exit_code == 1 and "is not published" in again.output

    code = _code(doc_id)
    runner.invoke(app, ["review", "approve", str(doc_id), "--code", code, "--by", "Ann"])
    assert all_rows(db)[0]["is_published"] is True


def test_cli_takedown_needs_a_reason_and_a_name(db: Engine, cli_env: Settings) -> None:
    doc_id = _publish_one(cli_env, db)
    for args in (
        (),
        ("--by", "Ann"),
        ("--reason", "wrong"),
        ("--reason", "  ", "--by", "Ann"),
        ("--reason", "wrong", "--by", " "),
    ):
        assert _takedown(doc_id, *args).exit_code != 0
    assert all_rows(db)[0]["is_published"] is True


def test_cli_takedown_of_an_unknown_document(db: Engine, cli_env: Settings) -> None:
    for document in (uuid4(), "09999999", "BHP"):
        out = _takedown(document, "--reason", "wrong", "--by", "Ann")
        assert out.exit_code == 1 and "No document has that id" in out.output


def test_cli_takedown_of_a_duplicate_takes_down_the_summary_it_shows(
    db: Engine, cli_env: Settings
) -> None:
    """The same PDF under another announcement ID has no summary of its own."""
    doc_id = _publish_one(cli_env, db)
    shutil.copy(all_rows(db)[0]["file_path"], cli_env.input_dir / "BHP_02791299.pdf")
    worker = _worker(cli_env, db, FakeLLMClient([]))
    worker.tick()
    worker.tick()
    assert sorted(str(r["status"]) for r in all_rows(db)) == ["duplicate", "success"]
    out = _takedown("02791299", "--reason", "wrong", "--by", "Ann")
    assert out.exit_code == 0, out.output
    assert f"{doc_id}: taken down" in out.output and "same content" in out.output
    assert not any(r["is_published"] for r in all_rows(db))


def test_cli_takedown_shows_in_langfuse(
    db: Engine, cli_env: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_id = _publish_one(cli_env, db)
    seen: list[dict[str, Any]] = []

    class Recorder(NoopTracer):
        def score(self, **kw: Any) -> None:
            seen.append(kw)

    monkeypatch.setattr(langfuse_tracer, "make_tracer", lambda _s: Recorder())
    with db.begin() as c:
        c.execute(text("update documents set langfuse_trace_id = 'trace'"))
    assert _takedown(doc_id, "--reason", "wrong", "--by", "Ann").exit_code == 0
    assert seen == [
        {"trace_id": "trace", "name": "taken_down", "value": True, "comment": "Ann: wrong"}
    ]
