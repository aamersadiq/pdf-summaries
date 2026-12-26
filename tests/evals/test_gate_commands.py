"""`pdfsum eval run`, `runs` and `accept` as typed. No model and no Langfuse is reached."""

import re
import signal
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from tests.evals import run_helpers as h
from typer.testing import CliRunner, Result

from pdfsum.cli import app
from pdfsum.config import Settings, get_settings
from pdfsum.db.schema import eval_runs, llm_calls
from pdfsum.evals import gate_commands
from pdfsum.evals.cases import save_facts, save_manifest

NO_DATABASE = "postgresql://pdfsum:secret-word@127.0.0.1:1/pdfsum"  # nothing listens there


class Factory:
    """Stands in for the model factory and records what it was asked for."""

    def __init__(self, scripted: h.ScriptedModels) -> None:
        self.scripted = scripted
        self.asked: list[tuple[str, str]] = []

    def __call__(self, settings: Settings, role: str) -> tuple[Any, str]:
        self.asked.append((settings.llm_provider, role))
        if role == "summary":
            return self.scripted.summary, h.SONNET
        return self.scripted.judge, h.OPUS


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project folder with one reviewed case; settings come only from the environment."""
    monkeypatch.chdir(tmp_path)  # no .env here
    for name, value in {
        "EVAL_DATASET_DIR": tmp_path / "dataset",
        "PROMPTS_DIR": h.ROOT / "prompts",
        "PRICES_FILE": h.ROOT / "config" / "prices.yaml",
        "TONE_DENYLIST_FILE": h.ROOT / "config" / "tone_denylist.txt",
        "EVAL_THRESHOLDS_FILE": tmp_path / "thresholds.yaml",
        "LLM_PROVIDER": "anthropic",
        "ANTHROPIC_API_KEY": "",
        "DATABASE_URL": NO_DATABASE,
    }.items():
        monkeypatch.setenv(name, str(value))
    (tmp_path / "evals" / "cases").mkdir(parents=True)
    limits = (h.ROOT / "config" / "eval_thresholds.yaml").read_text(encoding="utf-8")
    (tmp_path / "thresholds.yaml").write_text(
        limits.replace("min_reviewed_cases: 30", "min_reviewed_cases: 1"), encoding="utf-8"
    )
    case = h.make_case(h.make_settings(tmp_path), 1)
    save_manifest(tmp_path / "evals" / "manifest.yaml", [case.case])
    assert case.facts is not None
    save_facts(case.facts, tmp_path / "evals")
    return tmp_path


@pytest.fixture
def database(
    project: Path, db: Engine, pg_url: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Engine]:
    monkeypatch.setenv("DATABASE_URL", pg_url.replace("+psycopg2", ""))
    clear = text("TRUNCATE eval_runs CASCADE")
    with db.begin() as conn:
        conn.execute(clear)
    yield db
    with db.begin() as conn:
        conn.execute(clear)


def _use(monkeypatch: pytest.MonkeyPatch, scripted: h.ScriptedModels) -> Factory:
    factory = Factory(scripted)
    monkeypatch.setattr(gate_commands, "make_llm_client", factory)
    return factory


def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    get_settings.cache_clear()


def _eval(*args: str) -> Result:
    return CliRunner().invoke(app, ["eval", *args])


@pytest.mark.integration
def test_a_run_uses_ollama_unless_anthropic_is_typed(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = _use(monkeypatch, h.good_models(1, provider="ollama"))
    result = _eval("run")
    assert result.exit_code == 1, result.output
    assert factory.asked == [("ollama", "summary"), ("ollama", "judge")]
    assert "TRIAL RUN (cannot pass: only Claude runs count)" in result.output
    assert "FAILED" not in result.output
    before = result.output.split("Run v1-")[0]
    for words in ("ollama", h.SONNET, h.OPUS, "prompts v1", "1 case(s)", "3 model calls"):
        assert words in before
    assert "Report: " in result.output


@pytest.mark.integration
def test_run_then_accept(project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    _key(monkeypatch)
    _use(monkeypatch, h.good_models(1))
    result = _eval("run", "--provider", "anthropic")
    assert result.exit_code == 0, result.output
    assert "PASSED" in result.output and "US$20" in result.output
    found = re.search(r"eval accept (\S+)", result.output)
    assert found is not None
    run_id = found.group(1)

    listed = _eval("runs")
    assert listed.exit_code == 0 and run_id in listed.output and "passed" in listed.output
    assert "baseline" not in listed.output

    accepted = _eval("accept", run_id, "--by", "Ann")
    assert accepted.exit_code == 0 and "Accepted by Ann" in accepted.output
    twice = _eval("accept", run_id, "--by", "Bob")
    assert twice.exit_code == 0 and "Nothing changed: Ann" in twice.output
    with database.connect() as conn:
        assert conn.execute(select(eval_runs.c.accepted_by)).scalar_one() == "Ann"
    assert "accepted by Ann  (baseline)" in _eval("runs").output


@pytest.mark.integration
def test_a_failed_run_is_re_scored_without_a_model_a_key_or_langfuse(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = project / "thresholds.yaml"
    mild = limits.read_text(encoding="utf-8")
    _key(monkeypatch)
    _use(monkeypatch, h.ScriptedModels([h.summary()], [h.grade(4), h.cover()]))
    assert _eval("run", "--provider", "anthropic").exit_code == 1
    with database.connect() as conn:
        old = conn.execute(select(eval_runs)).one()

    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    get_settings.cache_clear()
    factory = _use(monkeypatch, h.good_models(1))

    def no_langfuse(*_: Any) -> None:
        raise AssertionError("nothing is sent to Langfuse")

    monkeypatch.setattr("pdfsum.tracing.langfuse_tracer.make_tracer", no_langfuse)
    still = _eval("rescore", str(old.id))
    assert still.exit_code == 1 and "FAILED" in still.output, still.output
    # The limits file is read again each time.
    limits.write_text(mild.replace("\navg_faithfulness: 4.5", "\navg_faithfulness: 4"), "utf-8")
    result = _eval("rescore", str(old.id))
    assert result.exit_code == 0, result.output
    assert "PASSED" in result.output and "US$0" in result.output and "No model" in result.output
    assert old.run_name in result.output and factory.asked == []

    found = re.search(r"eval accept (\S+)", result.output)
    assert found is not None
    listed = _eval("runs").output.splitlines()
    assert [f"re-score of {old.id}" in line for line in listed] == [True, True, False]
    assert "Accepted by Ann" in _eval("accept", found.group(1), "--by", "Ann").output


@pytest.mark.integration
def test_a_refused_re_score_says_why(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = "11111111-2222-3333-4444-555555555555"
    result = _eval("rescore", unknown)
    assert result.exit_code == 1 and "No eval run has that id" in result.output
    (project / "thresholds.yaml").write_text("min_reviewed_cases: 1\n", encoding="utf-8")
    result = _eval("rescore", unknown)
    assert result.exit_code == 1 and "thresholds.yaml" in result.output
    assert "no runs yet" in _eval("runs").output


@pytest.mark.integration
def test_accept_uses_the_os_user_and_asks_when_there_is_none(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(monkeypatch)
    _use(monkeypatch, h.good_models(1))
    _eval("run", "--provider", "anthropic")
    with database.connect() as conn:
        run_id = str(conn.execute(select(eval_runs.c.id)).scalar_one())

    def nobody() -> str:
        raise KeyError("uid not found")

    monkeypatch.setattr("getpass.getuser", nobody)
    refused = _eval("accept", run_id)
    assert refused.exit_code == 1 and "--by" in refused.output
    monkeypatch.setattr("getpass.getuser", lambda: "me")
    assert "Accepted by me" in _eval("accept", run_id).output


@pytest.mark.integration
def test_a_failed_run_exits_1_and_cannot_be_accepted(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(monkeypatch)
    _use(monkeypatch, h.ScriptedModels([h.summary()], [h.grade(2), h.cover()]))
    result = _eval("run", "--provider", "anthropic")
    assert result.exit_code == 1 and "FAILED" in result.output
    assert "Lowest faithfulness is 2" in result.output
    with database.connect() as conn:
        run_id = str(conn.execute(select(eval_runs.c.id)).scalar_one())
    refused = _eval("accept", run_id)
    assert refused.exit_code == 1 and "did not pass" in refused.output


@pytest.mark.integration
def test_the_limit_can_be_typed(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(monkeypatch)
    models = h.good_models(1)
    _use(monkeypatch, models)
    result = _eval("run", "--provider", "anthropic", "--max-cost-usd", "0.001")
    assert result.exit_code == 1 and "spending limit of US$0.001" in result.output
    assert models.calls == 1


@pytest.mark.integration
@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_a_limit_that_is_no_limit_is_refused(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    factory = _use(monkeypatch, h.good_models(1))
    result = _eval("run", f"--max-cost-usd={value}")
    assert result.exit_code == 1 and "above 0" in result.output
    assert factory.asked == []


@pytest.mark.parametrize("provider", ["ollama", "anthropic"])
def test_no_call_is_made_without_a_database(
    project: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    _key(monkeypatch)
    factory = _use(monkeypatch, h.good_models(1))
    result = _eval("run", "--provider", provider)
    assert result.exit_code == 1 and "database cannot be reached" in result.output
    assert "secret-word" not in result.output and factory.asked == []
    run_id = "11111111-2222-3333-4444-555555555555"
    for command in (("runs",), ("rescore", run_id), ("accept", run_id, "--by", "A")):
        other = _eval(*command)
        assert other.exit_code == 1 and "database cannot be reached" in other.output


def test_anthropic_needs_a_key(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    factory = _use(monkeypatch, h.good_models(1))
    result = _eval("run", "--provider", "anthropic")
    assert result.exit_code == 1 and "ANTHROPIC_API_KEY" in result.output
    assert factory.asked == []


def test_an_answer_key_that_cannot_be_read_stops_the_run(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It may be a reviewed one: left out, the run would pass on fewer cases than it should."""
    factory = _use(monkeypatch, h.good_models(1))
    path = project / "evals" / "cases" / "results-001" / "facts.yaml"
    path.write_text("reviewed: true\n", encoding="utf-8")
    result = _eval("run")
    assert result.exit_code == 1 and "facts.yaml" in result.output
    assert "Nothing was run" in result.output and factory.asked == []


def test_an_empty_test_set_is_no_pass(project: Path) -> None:
    save_manifest(project / "evals" / "manifest.yaml", [])
    result = _eval("run")
    assert result.exit_code == 1 and "empty" in result.output


@pytest.mark.integration
def test_a_missing_pdf_stops_the_run_before_any_call(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = h.good_models(1)
    _use(monkeypatch, models)
    (project / "dataset" / "results-001.pdf").unlink()
    result = _eval("run")
    assert result.exit_code == 1 and "missing file" in result.output
    assert models.calls == 0 and "no runs yet" in _eval("runs").output


@pytest.mark.integration
def test_too_few_reviewed_cases_are_said_before_the_money_is_spent(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(monkeypatch)
    monkeypatch.setenv("EVAL_THRESHOLDS_FILE", str(h.ROOT / "config" / "eval_thresholds.yaml"))
    _use(monkeypatch, h.good_models(1))
    result = _eval("run", "--provider", "anthropic")
    assert result.exit_code == 1
    assert "This run cannot pass: it needs 30 cases" in result.output.split("Run v1-")[0]


def test_a_wrong_thresholds_file_stops_the_run(project: Path) -> None:
    (project / "thresholds.yaml").write_text("min_reviewed_cases: 1\n", encoding="utf-8")
    result = _eval("run")
    assert result.exit_code == 1 and "thresholds.yaml" in result.output


@pytest.fixture
def harmless_sigterm() -> Iterator[None]:
    """Without the command's own handler, SIGTERM would end the test run itself."""
    before = signal.signal(signal.SIGTERM, lambda *_: None)
    yield
    signal.signal(signal.SIGTERM, before)


@pytest.mark.integration
def test_docker_stop_keeps_the_calls_that_ended(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch, harmless_sigterm: None
) -> None:
    models = h.good_models(1, provider="ollama")
    answer = models.judge.generate

    def stopped(**kw: Any) -> Any:
        signal.raise_signal(signal.SIGTERM)
        return answer(**kw)

    models.judge.generate = stopped  # type: ignore[method-assign]
    _use(monkeypatch, models)
    handler = signal.getsignal(signal.SIGTERM)
    result = _eval("run")
    assert result.exit_code != 0 and models.judge.calls == []
    assert signal.getsignal(signal.SIGTERM) is handler  # put back
    with database.connect() as conn:
        (call,) = conn.execute(select(llm_calls)).all()
        (row,) = conn.execute(select(eval_runs)).all()
    assert (call.kind, call.eval_run_id) == ("single", row.id)
    assert row.finished_at is None and row.passed is None
    assert "unfinished" in _eval("runs").output


@pytest.mark.integration
def test_docker_stop_keeps_the_draft_calls_that_ended(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch, harmless_sigterm: None
) -> None:
    (project / "evals" / "cases" / "results-001" / "facts.yaml").unlink()
    client = h.ScriptedModels([], [h.bad_answer()], provider="ollama").judge
    answer = client.generate

    def stopped(**kw: Any) -> Any:
        if client.calls:
            signal.raise_signal(signal.SIGTERM)
        return answer(**kw)

    client.generate = stopped  # type: ignore[method-assign]
    monkeypatch.setattr("pdfsum.evals.commands.make_llm_client", lambda *_: (client, h.OPUS))
    result = _eval("draft-facts")
    assert result.exit_code != 0 and len(client.calls) == 1
    with database.connect() as conn:
        rows = conn.execute(select(llm_calls).where(llm_calls.c.kind == "draft_facts")).all()
    assert [row.outcome for row in rows] == ["SchemaError"]


@pytest.mark.integration
def test_a_reviewed_case_that_dropped_out_is_named_on_screen(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(monkeypatch)
    settings = h.make_settings(project)
    first, second = (h.make_case(settings, n) for n in (1, 2))
    save_manifest(project / "evals" / "manifest.yaml", [first.case, second.case])
    assert second.facts is not None
    path = save_facts(second.facts, project / "evals")
    _use(monkeypatch, h.good_models(2))
    found = re.search(r"eval accept (\S+)", _eval("run", "--provider", "anthropic").output)
    assert found is not None
    _eval("accept", found.group(1), "--by", "Ann")

    path.unlink()
    _use(monkeypatch, h.ScriptedModels([h.summary()] * 2, [h.grade(), h.cover(), h.grade()]))
    result = _eval("run", "--provider", "anthropic")
    assert result.exit_code == 0, result.output  # nothing fails, so it has to be said
    assert "- results-002: it no longer has an answer key" in result.output


@pytest.mark.integration
def test_the_commands_say_how_to_stop_them(
    project: Path, database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the first call: `docker compose stop`, the obvious guess, does not stop them."""
    models = h.good_models(1, provider="ollama")
    _use(monkeypatch, models)
    before = _eval("run").output.split("Run v1-")[0]
    assert "press Ctrl+C" in before and "`docker compose stop` does not stop it" in before

    (project / "evals" / "cases" / "results-001" / "facts.yaml").unlink()
    client = h.ScriptedModels([], [h.bad_answer()] * 2, provider="ollama").judge
    monkeypatch.setattr("pdfsum.evals.commands.make_llm_client", lambda *_: (client, h.OPUS))
    before = _eval("draft-facts").output.split("results-001: failed")[0]
    assert "press Ctrl+C" in before and "`docker compose stop` does not stop it" in before
