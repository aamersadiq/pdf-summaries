"""The `pdfsum eval` commands: the offline test set's files and tools."""

from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from pdfsum.config import Settings, get_settings
from pdfsum.db.engine import make_engine
from pdfsum.db.llm_calls import database_problem, record_case_calls
from pdfsum.evals.add import add_case
from pdfsum.evals.cases import (
    DATASET,
    EVALS_DIR,
    KINDS,
    CasesError,
    EvalCase,
    Facts,
    load_facts,
    load_manifest,
)
from pdfsum.evals.draft import cases_without_facts, draft_cases
from pdfsum.evals.interrupt import HOW_TO_STOP, sigterm_like_ctrl_c
from pdfsum.llm.costs import Prices, load_prices
from pdfsum.llm.factory import make_llm_client
from pdfsum.logging import configure_logging
from pdfsum.summarise.summariser import CallRecord

if TYPE_CHECKING:
    from langfuse.api import LangfuseAPI

eval_app = typer.Typer(
    help="The offline test set: build it, run it, accept a run.", no_args_is_help=True
)


class Provider(StrEnum):
    ollama = "ollama"
    anthropic = "anthropic"


def stop(message: str) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(1)


def need_key(settings: Settings) -> None:
    """Stop if Claude is to be called without a key."""
    if settings.llm_provider == "anthropic" and not settings.anthropic_api_key.get_secret_value():
        raise stop("--provider anthropic needs ANTHROPIC_API_KEY. Set it in .env.")


def open_books(settings: Settings) -> tuple[Prices, Engine]:
    """The price table, and the database the calls are recorded in (not connected yet)."""
    try:
        return load_prices(settings.prices_file), make_engine(
            settings.database_url.get_secret_value(),
            timeout_seconds=settings.database_timeout_seconds,
        )
    except (OSError, ValueError, SQLAlchemyError) as exc:
        # Not the error's text: it may hold the database URL.
        raise stop(f"Cannot use PRICES_FILE or DATABASE_URL ({type(exc).__name__}).") from exc


def manifest_cases() -> list[EvalCase]:
    """The cases of the test set, or a stop that says what is wrong with the manifest."""
    try:
        return load_manifest(EVALS_DIR / "manifest.yaml")
    except CasesError as exc:
        raise stop(str(exc)) from exc


@eval_app.command("add")
def add(
    pdf: Annotated[
        Path,
        typer.Argument(help="The PDF: a path, or a path inside the dataset folder."),
    ],
    kind: Annotated[str, typer.Option("--kind", help=f"One of: {', '.join(KINDS)}.")],
) -> None:
    """Copy a PDF into the dataset folder and list it in evals/manifest.yaml."""
    configure_logging()
    settings = get_settings()
    dataset = settings.eval_dataset_dir
    source = pdf if pdf.is_file() else dataset / pdf
    if not source.is_file():
        raise stop(
            f"No file {pdf} (also looked in {dataset}). Copy it into the dataset folder's "
            "incoming/ and run `eval add incoming/<name>.pdf --kind <kind>`."
        )
    try:
        case = add_case(source, kind, dataset_dir=dataset, max_pages=settings.max_pages)
    except (CasesError, OSError) as exc:
        raise stop(f"Not added: {exc}") from exc
    typer.echo(f"Added {case.case_id} ({case.pages} pages) as {dataset / case.filename}.")


@eval_app.command("draft-facts")
def draft_facts(
    provider: Annotated[
        Provider,
        typer.Option(help="Who drafts. anthropic is paid; LLM_PROVIDER is not used here."),
    ] = Provider.ollama,
) -> None:
    """Draft facts.yaml, with reviewed: false, for every case that has none."""
    configure_logging()
    settings = get_settings().model_copy(update={"llm_provider": provider.value})
    cases = manifest_cases()
    todo = cases_without_facts(cases, EVALS_DIR)
    if not todo:
        typer.echo(f"Nothing to draft: all {len(cases)} cases have a facts.yaml.")
        return
    need_key(settings)
    prices, engine = open_books(settings)

    def record(case_id: str, calls: list[CallRecord]) -> None:
        with engine.begin() as conn:
            record_case_calls(conn, case_id, calls, settings.draft_prompt_version, prices)

    try:
        # Every call is written to llm_calls, so none is made without somewhere to write it.
        problem = database_problem(engine)
        if problem is not None:
            raise stop(problem)
        client, model = make_llm_client(settings, "judge")
        planned = f"{len(todo)} call" + ("" if len(todo) == 1 else "s")
        typer.echo(
            f"Provider {provider.value}, model {model}: {planned}, one per case "
            "(and one more for a case whose answer is unusable)."
        )
        typer.echo(HOW_TO_STOP)
        with sigterm_like_ctrl_c():
            run = draft_cases(
                todo,
                client,
                model,
                evals_dir=EVALS_DIR,
                dataset_dir=settings.eval_dataset_dir,
                prompt_version=settings.draft_prompt_version,
                prompts_dir=settings.prompts_dir,
                long_doc_pages=settings.long_doc_pages,
                prices=prices,
                record=record,
                echo=typer.echo,
            )
    finally:
        engine.dispose()
    counts = f"{len(run.drafted)} drafted, {len(run.failed)} failed"
    if run.not_attempted:
        counts += f", {len(run.not_attempted)} not attempted"
    typer.echo(f"{counts}.")
    typer.echo(
        f"Provider {provider.value}: {run.calls} call(s), {run.spend.input_tokens} input tokens, "
        f"{run.spend.output_tokens} output tokens, cost US${run.spend.cost_usd}."
    )
    if run.failed or run.stopped:
        raise typer.Exit(1)


def _langfuse_api(settings: Settings) -> "LangfuseAPI":
    # Imported here: loading the Langfuse SDK is slow, and the healthcheck runs every 15 s.
    from pdfsum.tracing.langfuse_tracer import make_client

    return make_client(settings).api


@eval_app.command("sync-dataset")
def sync_dataset() -> None:
    """Mirror the cases and their facts to the Langfuse dataset. The PDFs are not sent."""
    configure_logging()
    settings = get_settings()
    if not settings.langfuse_enabled:
        raise stop("Langfuse is off (LANGFUSE_ENABLED=false): nothing was synced.")
    if not settings.langfuse_public_key or not settings.langfuse_secret_key.get_secret_value():
        raise stop(
            "Langfuse is not configured: LANGFUSE_PUBLIC_KEY or LANGFUSE_SECRET_KEY is empty."
        )
    from pdfsum.evals import sync

    cases = manifest_cases()
    facts: dict[str, Facts] = {}
    broken: list[EvalCase] = []
    for case in cases:
        try:
            answer = load_facts(case, long_doc_pages=settings.long_doc_pages)
        except CasesError as exc:
            typer.echo(str(exc), err=True)
            broken.append(case)
            continue
        if answer is not None:
            facts[case.case_id] = answer
    try:
        report = sync.sync_dataset(
            _langfuse_api(settings), cases, facts, keep={case.case_id for case in broken}
        )
    except Exception as exc:
        # An API error's text holds the whole response: its type and status say enough.
        status = getattr(exc, "status_code", None)
        detail = f" (HTTP {status})" if status else ""
        raise stop(
            f"Langfuse at {settings.langfuse_host} could not be used: "
            f"{type(exc).__name__}{detail}. Check it is up, then run this again."
        ) from exc

    typer.echo(
        f"Dataset {DATASET}: {len(report.created)} created, {len(report.updated)} updated, "
        f"{len(report.unchanged)} unchanged, {len(report.archived)} archived."
    )
    broken_ids = {case.case_id for case in broken}
    for label, case_ids in (
        ("Archived", report.archived),
        ("No facts yet", [i for i in report.skipped if i not in broken_ids]),
        ("Not synced, facts.yaml is invalid", sorted(broken_ids)),
        ("Not reviewed yet", [i for i, f in facts.items() if not f.reviewed]),
    ):
        if case_ids:
            typer.echo(f"{label}: {', '.join(case_ids)}")
    if broken:
        raise typer.Exit(1)
