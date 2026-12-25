"""`pdfsum eval draft-facts`: the judge model drafts a case's answer key, a person corrects it.

The model writes only the facts and the traps. Code sets ``case_id`` and ``reviewed: false``,
repairs the fact ids, checks the limits and points out figures the PDF's text does not have.
"""

import itertools
import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NamedTuple

import structlog
from pydantic import BaseModel

from pdfsum.checks.checks import figures_not_in_source
from pdfsum.evals.cases import (
    EvalCase,
    FactItem,
    Facts,
    facts_path,
    max_facts,
    save_facts,
    verify_dataset,
)
from pdfsum.llm.base import LLMClient, PdfInput, PermanentLLMError, SchemaError
from pdfsum.pdf.tools import has_text_layer, page_texts
from pdfsum.summarise.prompts import load_prompt

_FACT_ID = re.compile(r"[a-z0-9]+([-_][a-z0-9]+)*")
_MAX_REASON_CHARS = 300

log = structlog.get_logger(__name__)


# The docstrings of the answer models are sent to the model with the schema, so they must
# agree with the prompt.


class DraftFact(BaseModel):
    """One fact a summary must include, and the figures in it, written as in the PDF."""

    id: str = ""
    fact: str
    figures: list[str]


class FactsDraft(BaseModel):
    """The facts a summary must include and the likely mistakes it must not make."""

    must_include: list[DraftFact]
    must_not_include: list[str]


class Drafted(NamedTuple):
    facts: Facts
    not_found: list[str] | None
    """Figures the PDF's text does not have; None when it has no text to check against."""
    model: str


def draft_facts(
    client: LLMClient,
    model: str,
    case: EvalCase,
    pdf_path: Path,
    *,
    prompt_version: str,
    prompts_dir: Path,
    long_doc_pages: int,
) -> Drafted:
    """Draft one case's answer key from the whole PDF. An unusable answer is asked for again.

    Raises ``PermanentLLMError("too_large")`` without a call for a PDF that does not fit one
    request, and ``SchemaError`` after a second unusable answer.
    """
    template = load_prompt("draft_facts", prompt_version, prompts_dir)
    if not client.fits_single_request(pdf_path, case.pages):
        raise PermanentLLMError("too_large")
    limit = max_facts(case.pages, long_doc_pages)
    limits = json.dumps({"pages": case.pages, "max_must_include": limit})
    prompt = f"{template}\n----- BEGIN LIMITS -----\n{limits}\n----- END LIMITS -----"
    pdf = PdfInput(pdf_path, 1, case.pages)

    def ask(text: str) -> tuple[FactsDraft, str]:
        result = client.generate(kind="judge", prompt=text, schema=FactsDraft, model=model, pdf=pdf)
        count = len(result.parsed.must_include)
        if not 1 <= count <= limit or not all(f.fact.strip() for f in result.parsed.must_include):
            raise SchemaError(
                result.raw,
                f"must_include has {count} facts; it needs at least 1 and at most {limit}, "
                "none of them empty",
                call=result.call,
            )
        return result.parsed, result.model

    try:
        draft, answered_by = ask(prompt)
    except SchemaError as exc:
        draft, answered_by = ask(
            f"{prompt}\n\nYour previous answer was not valid: {exc.error}\n"
            "Return only JSON that matches the schema."
        )

    facts = _to_facts(case.case_id, draft)
    texts = page_texts(pdf_path)
    not_found = None
    if has_text_layer(texts):
        written = [text for item in facts.must_include for text in (*item.figures, item.fact)]
        not_found = figures_not_in_source(written, texts)
    return Drafted(facts, not_found, answered_by)


def _to_facts(case_id: str, draft: FactsDraft) -> Facts:
    ids = _fact_ids([item.id for item in draft.must_include])
    return Facts(
        case_id=case_id,
        reviewed=False,
        must_include=[
            FactItem(
                id=fact_id,
                fact=item.fact.strip(),
                figures=[figure.strip() for figure in item.figures if figure.strip()],
            )
            for fact_id, item in zip(ids, draft.must_include, strict=True)
        ],
        must_not_include=[trap.strip() for trap in draft.must_not_include if trap.strip()],
    )


def _fact_ids(wanted: list[str]) -> list[str]:
    """The model's ids where they are usable and new; ``fact-<n>`` for the others."""
    ids: list[str | None] = []
    for fact_id in wanted:
        if _FACT_ID.fullmatch(fact_id) and fact_id not in ids:
            ids.append(fact_id)
        else:
            ids.append(None)
    taken = set(ids)
    spare = (f"fact-{n}" for n in itertools.count(1) if f"fact-{n}" not in taken)
    return [fact_id or next(spare) for fact_id in ids]


def cases_without_facts(cases: Sequence[EvalCase], evals_dir: Path) -> list[EvalCase]:
    """The cases with no ``facts.yaml``. One that exists is a person's: it is left alone."""
    return [case for case in cases if not facts_path(case.case_id, evals_dir).exists()]


def draft_cases(
    cases: Sequence[EvalCase],
    client: LLMClient,
    model: str,
    *,
    evals_dir: Path,
    dataset_dir: Path,
    prompt_version: str,
    prompts_dir: Path,
    long_doc_pages: int,
    echo: Callable[[str], None],
) -> list[str]:
    """Draft every case that has no answer key. Returns the case_ids that failed.

    One case's failure is reported and the others go on.
    """
    failed = []
    for case in cases_without_facts(cases, evals_dir):
        try:
            problems = verify_dataset([case], dataset_dir)
            if problems:
                echo(problems[0])
                failed.append(case.case_id)
                continue
            drafted = draft_facts(
                client,
                model,
                case,
                dataset_dir / case.filename,
                prompt_version=prompt_version,
                prompts_dir=prompts_dir,
                long_doc_pages=long_doc_pages,
            )
            path = save_facts(
                drafted.facts,
                evals_dir,
                header=_header(case, drafted, prompt_version, long_doc_pages),
            )
        except Exception as exc:
            log.warning("draft_facts_failed", case_id=case.case_id, error=type(exc).__name__)
            echo(f"{case.case_id}: failed: {_reason(exc)}")
            failed.append(case.case_id)
            continue
        echo(f"{case.case_id}: drafted {path}")
        if drafted.not_found is None:
            echo("  The PDF has no text, so the figures could not be checked. Check each one.")
        elif drafted.not_found:
            echo(f"  Not found in the PDF text, check these: {', '.join(drafted.not_found)}")
    return failed


def _header(case: EvalCase, drafted: Drafted, version: str, long_doc_pages: int) -> list[str]:
    lines = [
        f"Answer key for {case.case_id} ({case.filename}, {case.pages} pages).",
        f"Drafted by {drafted.model} with draft_facts_{version}. Check it against the PDF:",
        "- every fact is true and a reader must know it; add what is missing "
        f"(1 to {max_facts(case.pages, long_doc_pages)} facts);",
        "- figures are written exactly as in the PDF;",
        "- must_not_include holds mistakes a summary could easily make.",
        "Then set reviewed: true.",
    ]
    if drafted.not_found is None:
        lines.append("The PDF has no text: the figures were not checked.")
    elif drafted.not_found:
        lines.append(f"Not found in the PDF text: {', '.join(drafted.not_found)}")
    return lines


def _reason(exc: Exception) -> str:
    if isinstance(exc, PermanentLLMError) and exc.reason == "too_large":
        return (
            "the PDF is too large for one request to this provider. Use --provider anthropic, "
            "or write facts.yaml by hand."
        )
    if isinstance(exc, SchemaError):
        return f"the model's answer was not usable twice: {exc.error[:_MAX_REASON_CHARS]}"
    return f"{type(exc).__name__}: {str(exc)[:_MAX_REASON_CHARS]}"
