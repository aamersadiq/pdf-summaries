"""The `pdfsum eval` commands. No model and no Langfuse is reached."""

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, Row, delete, select, text
from tests.evals.test_sync import FakeLangfuse
from tests.fixtures.pdfs import make_text_pdf
from typer.testing import CliRunner, Result

from pdfsum.cli import app
from pdfsum.config import Settings, get_settings
from pdfsum.db.schema import llm_calls
from pdfsum.evals import commands
from pdfsum.evals.cases import load_manifest, save_manifest
from pdfsum.evals.draft import DraftFact, FactsDraft
from pdfsum.llm.base import CallMeta, LLMTimeoutError, SchemaError, Usage
from pdfsum.llm.fake import FakeLLMClient

ROOT = Path(__file__).resolve().parents[2]
NO_DATABASE = "postgresql://pdfsum:secret-word@127.0.0.1:1/pdfsum"  # nothing listens there


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty project folder with a dataset; settings come only from the environment."""
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.setenv("EVAL_DATASET_DIR", str(tmp_path / "dataset"))
    monkeypatch.setenv("PROMPTS_DIR", str(ROOT / "prompts"))
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    (tmp_path / "dataset" / "incoming").mkdir(parents=True)
    monkeypatch.setenv("PRICES_FILE", str(ROOT / "config" / "prices.yaml"))
    monkeypatch.setenv("DATABASE_URL", NO_DATABASE)
    (tmp_path / "evals").mkdir()
    save_manifest(tmp_path / "evals" / "manifest.yaml", [])
    make_text_pdf(tmp_path / "dataset" / "incoming" / "a.pdf", ["Raised $25 million."])
    return tmp_path


class Models:
    """Stands in for the model factory and records what it was asked for."""

    def __init__(self, client: FakeLLMClient) -> None:
        self.client = client
        self.providers: list[str] = []

    def __call__(self, settings: Settings, role: str) -> tuple[FakeLLMClient, str]:
        assert role == "judge"
        self.providers.append(settings.llm_provider)
        return self.client, f"{settings.llm_provider}-model"


def _answer() -> FactsDraft:
    return FactsDraft(
        must_include=[DraftFact(id="a", fact="Raised $25 million", figures=["$25m"])],
        must_not_include=[],
    )


def _eval(*args: str) -> Result:
    return CliRunner().invoke(app, ["eval", *args])


def test_add_finds_a_file_in_the_dataset_folder(project: Path) -> None:
    result = _eval("add", "incoming/a.pdf", "--kind", "capital-raising")
    assert result.exit_code == 0, result.output
    assert "capital-raising-001" in result.output
    assert load_manifest(project / "evals" / "manifest.yaml")[0].pages == 1


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("incoming/none.pdf", "--kind", "results"), "No file"),
        (("incoming/a.pdf", "--kind", "gossip"), "capital-raising"),
    ],
)
def test_add_says_why_not(project: Path, args: tuple[str, ...], message: str) -> None:
    result = _eval("add", *args)
    assert result.exit_code == 1
    assert message in result.output


@pytest.fixture
def database(project: Path, db: Engine, pg_url: str, monkeypatch: pytest.MonkeyPatch) -> Engine:
    """The migrated test database, as DATABASE_URL."""
    monkeypatch.setenv("DATABASE_URL", pg_url.replace("+psycopg2", ""))
    with db.begin() as conn:
        conn.execute(delete(llm_calls))
    return db


def _rows(engine: Engine) -> list[Row[Any]]:
    with engine.connect() as conn:
        return list(conn.execute(select(llm_calls).order_by(llm_calls.c.created_at)))


@pytest.mark.integration
def test_drafting_uses_ollama_unless_anthropic_is_typed(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _eval("add", "incoming/a.pdf", "--kind", "results")
    models = Models(FakeLLMClient([_answer()]))
    monkeypatch.setattr(commands, "make_llm_client", models)

    result = _eval("draft-facts")

    assert result.exit_code == 0, result.output
    assert models.providers == ["ollama"]  # LLM_PROVIDER=anthropic is ignored
    before = result.output.split("results-001:")[0]
    assert "ollama" in before and "ollama-model" in before and "1 call" in before
    assert "1 call(s), 0 input tokens, 0 output tokens, cost US$0" in result.output
    (row,) = _rows(database)
    assert (row.kind, row.test_case_id, row.document_id) == ("draft_facts", "results-001", None)
    assert (row.outcome, row.error, row.prompt_version) == ("ok", None, "v2")
    assert (row.model, row.page_range) == ("ollama-model", "1-1")


@pytest.mark.integration
def test_a_retry_and_its_cost_are_rows(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _eval("add", "incoming/a.pdf", "--kind", "results")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    get_settings.cache_clear()
    usage = Usage(1_000_000, 0, 0)
    bad = CallMeta(usage, "claude-opus-5-5", "anthropic", 3, "req_1")
    client = FakeLLMClient([SchemaError("no", "not JSON", call=bad), LLMTimeoutError("late")])
    monkeypatch.setattr(commands, "make_llm_client", Models(client))

    result = _eval("draft-facts", "--provider", "anthropic")

    assert result.exit_code == 1
    first, second = _rows(database)
    assert (first.outcome, first.error, first.input_tokens) == ("SchemaError", "not JSON", 10**6)
    assert first.cost_usd > 0 and first.provider_request_id == "req_1"
    assert (second.outcome, second.error, second.cost_usd) == ("LLMTimeoutError", "late", 0)
    assert f"cost US${first.cost_usd}" in result.output


@pytest.mark.parametrize("provider", ["ollama", "anthropic"])
def test_no_call_is_made_without_a_database(
    project: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    _eval("add", "incoming/a.pdf", "--kind", "results")  # works without a database
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    get_settings.cache_clear()
    models = Models(FakeLLMClient([]))
    monkeypatch.setattr(commands, "make_llm_client", models)

    result = _eval("draft-facts", "--provider", provider)

    assert result.exit_code == 1 and "database cannot be reached" in result.output
    assert "secret-word" not in result.output
    assert models.providers == []


@pytest.mark.integration
def test_no_call_is_made_on_a_database_that_is_not_migrated(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _eval("add", "incoming/a.pdf", "--kind", "results")
    models = Models(FakeLLMClient([]))
    monkeypatch.setattr(commands, "make_llm_client", models)
    rename = "ALTER TABLE llm_calls RENAME COLUMN {} TO {}"
    with database.begin() as conn:
        conn.execute(text(rename.format("test_case_id", "not_yet")))
    try:
        result = _eval("draft-facts")
    finally:
        with database.begin() as conn:
            conn.execute(text(rename.format("not_yet", "test_case_id")))
    assert result.exit_code == 1 and "not migrated" in result.output
    assert models.providers == []


@pytest.mark.integration
def test_a_row_that_cannot_be_written_exits_1(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _eval("add", "incoming/a.pdf", "--kind", "results")
    monkeypatch.setattr(commands, "make_llm_client", Models(FakeLLMClient([_answer()])))

    def gone(*args: Any) -> None:
        raise ConnectionError("gone")

    monkeypatch.setattr(commands, "record_case_calls", gone)
    result = _eval("draft-facts")
    assert result.exit_code == 1 and "COST NOT RECORDED" in result.output
    assert (project / "evals" / "cases" / "results-001" / "facts.yaml").is_file()


@pytest.mark.integration
def test_anthropic_needs_a_key(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _eval("add", "incoming/a.pdf", "--kind", "results")
    models = Models(FakeLLMClient([]))
    monkeypatch.setattr(commands, "make_llm_client", models)
    result = _eval("draft-facts", "--provider", "anthropic")
    assert result.exit_code == 1 and "ANTHROPIC_API_KEY" in result.output
    assert models.providers == []

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    get_settings.cache_clear()
    models.client = FakeLLMClient([_answer()])
    result = _eval("draft-facts", "--provider", "anthropic")
    assert result.exit_code == 0, result.output
    assert models.providers == ["anthropic"]


@pytest.mark.integration
def test_drafting_exits_1_when_a_case_failed(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _eval("add", "incoming/a.pdf", "--kind", "results")
    monkeypatch.setattr(
        commands, "make_llm_client", Models(FakeLLMClient([LLMTimeoutError("timed out")]))
    )
    result = _eval("draft-facts")
    assert result.exit_code == 1
    assert "results-001" in result.output and "timed out" in result.output


def test_sync_without_langfuse_says_so(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _eval("sync-dataset")
    assert result.exit_code == 1 and "LANGFUSE_PUBLIC_KEY" in result.output
    monkeypatch.setenv("LANGFUSE_ENABLED", "false")
    get_settings.cache_clear()
    result = _eval("sync-dataset")
    assert result.exit_code == 1 and "LANGFUSE_ENABLED" in result.output


@pytest.mark.integration
def test_sync_reports_what_it_did(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _eval("add", "incoming/a.pdf", "--kind", "results")
    fake = FakeLangfuse()
    monkeypatch.setattr(commands, "_langfuse_api", lambda settings: fake.api)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    get_settings.cache_clear()

    result = _eval("sync-dataset")
    assert result.exit_code == 0 and "No facts yet: results-001" in result.output

    monkeypatch.setattr(commands, "make_llm_client", Models(FakeLLMClient([_answer()])))
    _eval("draft-facts")
    result = _eval("sync-dataset")
    assert result.exit_code == 0 and "1 created" in result.output

    facts = project / "evals" / "cases" / "results-001" / "facts.yaml"
    facts.write_text("case_id: results-001\n", encoding="utf-8")
    result = _eval("sync-dataset")
    assert result.exit_code == 1 and "facts.yaml" in result.output
    assert "Archived" not in result.output  # an invalid file leaves the item as it was

    facts.unlink()
    result = _eval("sync-dataset")
    assert result.exit_code == 0 and "Archived: results-001" in result.output


def test_sync_reports_an_unreachable_langfuse(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(settings: Settings) -> None:
        raise ConnectionError("refused")

    monkeypatch.setattr(commands, "_langfuse_api", down)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    result = _eval("sync-dataset")
    assert result.exit_code == 1 and "Langfuse" in result.output


def _three_cases(project: Path) -> None:
    for n in range(1, 4):
        make_text_pdf(project / f"{n}.pdf", [f"Raised $25 million, note {n}."])
        _eval("add", f"{n}.pdf", "--kind", "results")


@pytest.mark.integration
@pytest.mark.parametrize(
    ("script", "counts"),
    [
        ([_answer()], "1 drafted, 0 failed, 2 not attempted."),
        ([LLMTimeoutError("late")], "0 drafted, 1 failed, 2 not attempted."),
    ],
    ids=["after-a-draft", "after-a-failure"],
)
def test_a_stopped_run_counts_only_what_was_drafted(
    project: Path,
    database: Engine,
    monkeypatch: pytest.MonkeyPatch,
    script: list[FactsDraft | Exception],
    counts: str,
) -> None:
    _three_cases(project)
    monkeypatch.setattr(commands, "make_llm_client", Models(FakeLLMClient(script)))

    def gone(*args: Any) -> None:
        raise ConnectionError("gone")

    monkeypatch.setattr(commands, "record_case_calls", gone)
    result = _eval("draft-facts")
    assert result.exit_code == 1
    assert counts in result.output


@pytest.mark.integration
def test_a_full_run_counts_drafted_and_failed(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _three_cases(project)
    client = FakeLLMClient([_answer(), LLMTimeoutError("late"), _answer()])
    monkeypatch.setattr(commands, "make_llm_client", Models(client))
    result = _eval("draft-facts")
    assert "2 drafted, 1 failed." in result.output
    assert "not attempted" not in result.output
