"""`pdfsum eval draft-facts`: the judge model drafts a case's answer key, a person corrects it.

The model writes only the facts and the traps. Code sets ``case_id`` and ``reviewed: false``,
repairs the fact ids, checks the limits and points out figures the PDF's text does not have.

Every model call, failed ones included, is handed to ``record`` as soon as its case ends.
"""

import itertools
import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import structlog
from pydantic import BaseModel

from pdfsum.checks.checks import figures_not_in_source
from pdfsum.db.llm_calls import Spend, call_row, spend
from pdfsum.evals.cases import (
    EvalCase,
    FactItem,
    Facts,
    facts_path,
    max_facts,
    save_facts,
    verify_dataset,
)
from pdfsum.evals.interrupt import finish_first
from pdfsum.evals.recording import cost_not_recorded
from pdfsum.llm.base import (
    CallMeta,
    LLMClient,
    LLMResult,
    PdfInput,
    PermanentLLMError,
    SchemaError,
)
from pdfsum.llm.costs import Prices
from pdfsum.pdf.tools import has_text_layer, page_texts
from pdfsum.summarise.prompts import load_prompt
from pdfsum.summarise.summariser import CallRecord

_FACT_ID = re.compile(r"[a-z0-9]+([-_][a-z0-9]+)*")
_MAX_REASON_CHARS = 300
NOT_CHECKED = (
    "Each number was looked for in the PDF's text, and a date or period only where it is listed "
    "in figures. Not checked: a date or period in a fact's sentence, a number's unit, currency "
    "or sign, or which fact it belongs to."
)

log = structlog.get_logger(__name__)


# The docstrings of the answer models are sent to the model with the schema, so they must
# agree with the prompt.


class DraftFact(BaseModel):
    """One main point a summary must include, as one sentence.

    figures: only what a reader needs for that point, written as in the PDF: usually one or two,
    three at most, dates included. Every number in the sentence is listed here.
    """

    id: str = ""
    fact: str
    figures: list[str]


class FactsDraft(BaseModel):
    """The facts a summary must include, most important first, and the likely mistakes."""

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
    calls: list[CallRecord],
) -> Drafted:
    """Draft one case's answer key from the whole PDF. An unusable answer is asked for again.

    Each model call is appended to ``calls``, whether it worked or not. Raises
    ``PermanentLLMError("too_large")`` without a call for a PDF that does not fit one request,
    and ``SchemaError`` after a second unusable answer.
    """
    template = load_prompt("draft_facts", prompt_version, prompts_dir)
    if not client.fits_single_request(pdf_path, case.pages):
        raise PermanentLLMError("too_large")
    limit = max_facts(case.pages, long_doc_pages)
    limits = json.dumps({"pages": case.pages, "max_must_include": limit})
    prompt = f"{template}\n----- BEGIN LIMITS -----\n{limits}\n----- END LIMITS -----"
    pdf = PdfInput(pdf_path, 1, case.pages)

    # Read before any call: a text layer that cannot be read must not waste a paid answer.
    texts = page_texts(pdf_path)

    def record(
        result: LLMResult[FactsDraft] | None = None,
        error: Exception | None = None,
        failed_call: CallMeta | None = None,
    ) -> None:
        calls.append(
            CallRecord(
                "draft_facts",
                None,
                (1, case.pages),
                result,
                None if error is None else str(error),
                None if error is None else type(error).__name__,
                model,
                failed_call=failed_call,
            )
        )

    def ask(text: str) -> tuple[FactsDraft, str]:
        try:
            result = client.generate(
                kind="draft_facts", prompt=text, schema=FactsDraft, model=model, pdf=pdf
            )
        except SchemaError as exc:
            record(error=exc, failed_call=exc.call)
            raise
        except Exception as exc:
            record(error=exc, failed_call=exc.call if isinstance(exc, PermanentLLMError) else None)
            raise
        count = len(result.parsed.must_include)
        if not 1 <= count <= limit or not all(f.fact.strip() for f in result.parsed.must_include):
            unusable = SchemaError(
                result.raw,
                f"must_include has {count} facts; it needs at least 1 and at most {limit}, "
                "none of them empty",
                call=result.call,
            )
            record(error=unusable, failed_call=result.call)
            raise unusable
        record(result)
        return result.parsed, result.model

    try:
        draft, answered_by = ask(prompt)
    except SchemaError as exc:
        draft, answered_by = ask(
            f"{prompt}\n\nYour previous answer was not valid: {exc.error}\n"
            "Return only JSON that matches the schema."
        )

    facts = _to_facts(case.case_id, draft)
    not_found = None
    if has_text_layer(texts):
        not_found = figures_not_in_source(
            [figure for item in facts.must_include for figure in item.figures],
            texts,
            [item.fact for item in facts.must_include],
        )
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


class DraftRun(NamedTuple):
    drafted: list[str]
    """The case_ids that have a new draft."""
    failed: list[str]
    """The case_ids that were tried and have no new draft."""
    not_attempted: list[str]
    """The case_ids a stopped run never got to."""
    stopped: bool
    """True when a call could not be recorded, so no more were made."""
    calls: int
    spend: Spend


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
    prices: Prices,
    record: Callable[[str, list[CallRecord]], None],
    echo: Callable[[str], None],
) -> DraftRun:
    """Draft every case that has no answer key.

    One case's failure is reported and the others go on. ``record(case_id, calls)`` writes a
    case's calls; if it fails, the run stops, because no more money may be spent unrecorded.
    """
    drafted_ids: list[str] = []
    failed: list[str] = []
    rows: list[dict[str, Any]] = []
    checked = stopped = False
    todo = cases_without_facts(cases, evals_dir)

    def keep(case_id: str, calls: list[CallRecord]) -> bool:
        """Write a case's calls, now that it has ended. False if that failed."""
        if not calls:
            return True
        case_rows = [call_row(call, prompt_version, prices) for call in calls]
        rows.extend(case_rows)
        with finish_first():
            try:
                record(case_id, calls)
            except Exception as exc:
                echo(f"{cost_not_recorded(case_id, case_rows, exc)}; a draft already made is kept.")
                return False
        return True

    for case in todo:
        calls: list[CallRecord] = []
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
                calls=calls,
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
        except BaseException:  # told to stop: keep the record of what was paid for
            keep(case.case_id, calls)
            raise
        else:
            drafted_ids.append(case.case_id)
            echo(f"{case.case_id}: drafted {path}")
            if drafted.not_found is None:
                echo("  The PDF has no text, so the figures could not be checked. Check each one.")
            else:
                checked = True
                if drafted.not_found:
                    missing = ", ".join(drafted.not_found)
                    echo(f"  Not found in the PDF text, check these: {missing}")

        if not keep(case.case_id, calls):
            stopped = True
            break
    if checked:
        echo(NOT_CHECKED)
    attempted = {*drafted_ids, *failed}
    not_attempted = [case.case_id for case in todo if case.case_id not in attempted]
    return DraftRun(drafted_ids, failed, not_attempted, stopped, len(rows), spend(rows))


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
    else:
        lines.append(NOT_CHECKED)
        if drafted.not_found:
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
