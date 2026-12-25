"""The `pdfsum eval` commands. No model and no Langfuse is reached."""

from pathlib import Path

import pytest
from tests.evals.test_sync import FakeLangfuse
from tests.fixtures.pdfs import make_text_pdf
from typer.testing import CliRunner, Result

from pdfsum.cli import app
from pdfsum.config import Settings, get_settings
from pdfsum.evals import commands
from pdfsum.evals.cases import load_manifest, save_manifest
from pdfsum.evals.draft import DraftFact, FactsDraft
from pdfsum.llm.base import LLMTimeoutError
from pdfsum.llm.fake import FakeLLMClient

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty project folder with a dataset; settings come only from the environment."""
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.setenv("EVAL_DATASET_DIR", str(tmp_path / "dataset"))
    monkeypatch.setenv("PROMPTS_DIR", str(ROOT / "prompts"))
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    (tmp_path / "dataset" / "incoming").mkdir(parents=True)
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


def test_drafting_uses_ollama_unless_anthropic_is_typed(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _eval("add", "incoming/a.pdf", "--kind", "results")
    models = Models(FakeLLMClient([_answer()]))
    monkeypatch.setattr(commands, "make_llm_client", models)

    result = _eval("draft-facts")

    assert result.exit_code == 0, result.output
    assert models.providers == ["ollama"]  # LLM_PROVIDER=anthropic is ignored
    before = result.output.split("results-001:")[0]
    assert "ollama" in before and "ollama-model" in before and "1 call" in before


def test_anthropic_needs_a_key(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_drafting_exits_1_when_a_case_failed(
    project: Path, monkeypatch: pytest.MonkeyPatch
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


def test_sync_reports_what_it_did(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
