"""The worker's CLI commands: run, process and retry."""

from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import Engine
from tests.fixtures.pdfs import make_text_pdf
from tests.pipeline.helpers import all_rows, doc_row, names
from typer.testing import CliRunner

from pdfsum.cli import _worker, app
from pdfsum.config import Settings, get_settings
from pdfsum.db.documents import Claimed
from pdfsum.llm.base import PermanentLLMError
from pdfsum.pipeline import worker as worker_module
from pdfsum.pipeline.worker import Worker
from pdfsum.tracing import langfuse_tracer
from pdfsum.tracing.tracer import NoopTracer, Tracer

pytestmark = pytest.mark.integration

runner = CliRunner()
ID = "02791234"


@pytest.fixture
def cli_env(
    pg_url: str, db: Engine, folders: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Settings:
    """The CLI reads its settings from the environment, as in the container."""
    monkeypatch.chdir(tmp_path)  # so the repo's own .env is not read
    monkeypatch.setenv("DATABASE_URL", pg_url)
    monkeypatch.setenv("INPUT_DIR", str(folders.input_dir))
    monkeypatch.setenv("PROCESSED_DIR", str(folders.processed_dir))
    monkeypatch.setenv("FAILED_DIR", str(folders.failed_dir))
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    return folders


def _fails_once(claimed: Claimed, pdf_path: Path, n_pages: int) -> worker_module.SavedSummary:
    raise PermanentLLMError("model refused")


def test_retry_command_resets_failed_row_and_processes_from_failed_dir(
    db: Engine, cli_env: Settings
) -> None:
    pdf = make_text_pdf(cli_env.input_dir / f"BHP_{ID}.pdf", ["one"])
    result = Worker(cli_env, db, _fails_once).process_file(pdf)
    assert result.status == "failed"
    in_failed = Path(result.file_path)
    assert in_failed.parent == cli_env.failed_dir

    out = runner.invoke(app, ["retry", str(result.document_id)])

    assert out.exit_code == 0, out.output
    row = doc_row(db, result.document_id)
    assert (row["status"], row["attempts"], row["last_error"]) == ("pending", 0, None)
    assert row["file_path"] == str(in_failed)  # read from failed/ where it is

    worker = Worker(cli_env, db, worker_module.fake_summarise)
    assert worker.tick() == 1
    row = doc_row(db, result.document_id)
    assert row["status"] == "success"
    assert row["file_path"] == str(cli_env.processed_dir / f"{row['id']}_{pdf.name}")
    assert names(cli_env.failed_dir) == []


def test_retry_refuses_a_row_that_is_not_failed(db: Engine, cli_env: Settings) -> None:
    pdf = make_text_pdf(cli_env.input_dir / f"BHP_{ID}.pdf", ["one"])
    result = Worker(cli_env, db, worker_module.fake_summarise).process_file(pdf)
    out = runner.invoke(app, ["retry", str(result.document_id)])
    assert out.exit_code == 1
    assert "success" in out.output


def test_retry_refuses_a_row_without_announcement_id(db: Engine, cli_env: Settings) -> None:
    pdf = make_text_pdf(cli_env.input_dir / "report.pdf", ["one"])
    result = Worker(cli_env, db, worker_module.fake_summarise).process_file(pdf)
    assert result.last_error == "no_announcement_id"
    out = runner.invoke(app, ["retry", str(result.document_id)])
    assert out.exit_code == 1
    assert "announcement ID" in out.output
    assert doc_row(db, result.document_id)["status"] == "failed"


def test_retry_unknown_id(cli_env: Settings) -> None:
    out = runner.invoke(app, ["retry", "00000000-0000-0000-0000-000000000000"])
    assert out.exit_code == 1
    assert "No document" in out.output


def test_process_command_summarises_one_file(db: Engine, cli_env: Settings) -> None:
    pdf = make_text_pdf(cli_env.input_dir / f"BHP_{ID}.pdf", ["one", "two"])
    out = runner.invoke(app, ["process", str(pdf)])
    assert out.exit_code == 0, out.output
    assert "success" in out.output
    [row] = all_rows(db)
    assert row["status"] == "success"
    assert row["page_count"] == 2


def test_process_command_exits_1_when_the_file_fails(db: Engine, cli_env: Settings) -> None:
    pdf = make_text_pdf(cli_env.input_dir / "report.pdf", ["one"])
    out = runner.invoke(app, ["process", str(pdf)])
    assert out.exit_code == 1
    assert "no_announcement_id" in out.output


def test_run_refuses_claude_without_an_api_key(
    cli_env: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    out = runner.invoke(app, ["run"])
    assert out.exit_code == 2
    assert "ANTHROPIC_API_KEY" in out.output


def test_the_worker_gets_the_judge_of_its_provider(
    cli_env: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("PRICES_FILE", str(root / "config" / "prices.yaml"))
    monkeypatch.setenv("TONE_DENYLIST_FILE", str(root / "config" / "tone_denylist.txt"))
    monkeypatch.setenv("OLLAMA_JUDGE_MODEL", "judge-model")
    for provider, model in (("fake", None), ("ollama", "judge-model")):
        monkeypatch.setenv("LLM_PROVIDER", provider)
        get_settings.cache_clear()
        _, engine, worker = _worker()
        engine.dispose()
        assert (worker.judge.model if worker.judge else None) == model


def test_process_traces_the_document_and_closes_the_tracer(
    db: Engine, cli_env: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[bool] = []

    class Recording(NoopTracer):
        def shutdown(self) -> None:
            closed.append(True)

    seen: list[Settings] = []

    def make(settings: Settings) -> Tracer:
        seen.append(settings)
        return Recording()

    monkeypatch.setattr(langfuse_tracer, "make_tracer", make)
    pdf = make_text_pdf(cli_env.input_dir / f"BHP_{ID}.pdf", ["one"])
    out = runner.invoke(app, ["process", str(pdf)])
    assert out.exit_code == 0, out.output
    assert len(seen) == 1 and closed == [True]


def _damaged(cli_env: Settings, db: Engine) -> tuple[Worker, UUID]:
    pdf = make_text_pdf(cli_env.input_dir / f"BHP_{ID}.pdf", ["one"])
    pdf.write_bytes(pdf.read_bytes()[:300])
    worker = Worker(cli_env, db, worker_module.fake_summarise)
    result = worker.process_file(pdf)
    assert (result.status, result.last_error) == ("failed", f"corrupt: {ID}")
    return worker, result.document_id


def test_retry_of_a_damaged_pdf_takes_its_id_back_and_gives_it_up_again(
    db: Engine, cli_env: Settings
) -> None:
    worker, doc_id = _damaged(cli_env, db)
    out = runner.invoke(app, ["retry", str(doc_id)])
    assert out.exit_code == 0, out.output
    row = doc_row(db, doc_id)
    assert (row["status"], row["asx_announcement_id"]) == ("pending", ID)
    assert [worker.tick() for _ in range(3)] == [1, 0, 0]  # no loop
    row = doc_row(db, doc_id)
    assert (row["status"], row["asx_announcement_id"]) == ("failed", None)
    assert row["last_error"] == f"corrupt: {ID}"


def test_retry_of_a_damaged_pdf_is_refused_when_its_id_is_taken(
    db: Engine, cli_env: Settings
) -> None:
    worker, doc_id = _damaged(cli_env, db)
    good = worker.process_file(make_text_pdf(cli_env.input_dir / f"BHP_{ID}.pdf", ["one"]))
    assert good.status == "success"
    before = all_rows(db)
    out = runner.invoke(app, ["retry", str(doc_id)])
    assert out.exit_code == 1
    assert "announcement_id_conflict" in out.output and str(good.document_id) in out.output
    assert all_rows(db) == before
