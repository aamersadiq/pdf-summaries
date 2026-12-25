"""The two judges: a second model that grades a summary.

Neither judge retries or hides a failure: whatever goes wrong is raised, so a failed judge can
never look like a good grade. The caller decides what to do (LLM errors and ``SchemaError``,
which carries what the paid call used).

The prompt files have no placeholders. The data (summary, facts) is appended after them as JSON
between marker lines. JSON keeps each string on one line, so no text in it can pose as a marker.
"""

import json
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel, Field, model_validator

from pdfsum.evals.cases import Facts
from pdfsum.llm.base import LLMClient, LLMResult, PdfInput, PermanentLLMError, SchemaError
from pdfsum.summarise.prompts import load_prompt
from pdfsum.summarise.schema import Summary

_TOP_SCORE = 5


class Faithfulness(BaseModel):
    """How well the PDF supports the summary: 1 (mostly unsupported) to 5 (every claim)."""

    faithfulness: int = Field(ge=1, le=_TOP_SCORE)
    unsupported_claims: list[str]
    tone_issues: list[str]
    notes: str

    @model_validator(mode="after")
    def _top_score_has_no_claims(self) -> Self:
        # Only this contradiction could pass a doubtful summary. A low score with no claims
        # still holds it, so it is kept.
        if self.faithfulness == _TOP_SCORE and self.unsupported_claims:
            raise ValueError(f"a score of {_TOP_SCORE} cannot list unsupported claims")
        return self


class Coverage(BaseModel):
    """Which facts of a case are in the summary, and which traps it fell into.

    As returned by ``judge_coverage``, every fact id is in exactly one of the two lists and
    ``must_not_include_hits`` holds the text of each trap.
    """

    present_ids: list[str]
    missing_ids: list[str]
    must_not_include_hits: list[str]

    @property
    def coverage(self) -> float:
        """The share of the must-include facts that are present."""
        return len(self.present_ids) / (len(self.present_ids) + len(self.missing_ids))


def _block(name: str, data: Any) -> str:
    body = json.dumps(data, indent=2, ensure_ascii=False)
    return f"----- BEGIN {name} -----\n{body}\n----- END {name} -----"


def judge_faithfulness(
    client: LLMClient,
    model: str,
    pdf_path: Path,
    n_pages: int,
    summary: Summary,
    *,
    prompt_version: str,
    prompts_dir: Path = Path("prompts"),
) -> LLMResult[Faithfulness]:
    """Grade ``summary`` against the whole PDF, in one call.

    A PDF too large for one request raises ``PermanentLLMError("too_large")`` without a call.
    It is not judged in parts: against one part, every fact from the others looks unsupported.
    """
    template = load_prompt("judge_faithfulness", prompt_version, prompts_dir)
    if not client.fits_single_request(pdf_path, n_pages):
        raise PermanentLLMError("too_large")
    return client.generate(
        kind="judge",
        prompt=f"{template}\n{_block('SUMMARY', summary.model_dump())}",
        schema=Faithfulness,
        model=model,
        pdf=PdfInput(pdf_path, 1, n_pages),
    )


def judge_coverage(
    client: LLMClient,
    model: str,
    summary: Summary,
    facts: Facts,
    *,
    prompt_version: str,
    prompts_dir: Path = Path("prompts"),
) -> LLMResult[Coverage]:
    """Find which of the case's facts and traps are in ``summary`` (a text-only call).

    The model's ids are checked: an unknown id, or a fact both present and missing, raises
    ``SchemaError``. A fact it named in neither list counts as missing.
    """
    template = load_prompt("judge_coverage", prompt_version, prompts_dir)
    traps = {f"trap-{n}": text for n, text in enumerate(facts.must_not_include, start=1)}
    blocks = (
        _block("MUST_INCLUDE", [item.model_dump() for item in facts.must_include]),
        _block("MUST_NOT_INCLUDE", [{"id": i, "text": text} for i, text in traps.items()]),
        _block("SUMMARY", summary.model_dump()),
    )
    result = client.generate(
        kind="judge",
        prompt="\n\n".join((template, *blocks)),
        schema=Coverage,
        model=model,
    )
    return LLMResult(
        parsed=_checked(result, facts, traps),
        raw=result.raw,
        usage=result.usage,
        latency_ms=result.latency_ms,
        model=result.model,
        provider=result.provider,
        request_id=result.request_id,
    )


def _checked(result: LLMResult[Coverage], facts: Facts, traps: dict[str, str]) -> Coverage:
    """The model's answer, trusted only as far as its ids are real and consistent."""
    answer = result.parsed
    ids = [item.id for item in facts.must_include]
    present, missing = set(answer.present_ids), set(answer.missing_ids)
    hits = set(answer.must_not_include_hits)
    problems = [
        f"{label}: {', '.join(sorted(found))}"
        for label, found in (
            ("unknown fact ids", (present | missing) - set(ids)),
            ("ids both present and missing", present & missing),
            ("unknown trap ids", hits - traps.keys()),
        )
        if found
    ]
    if problems:
        raise SchemaError(result.raw, "; ".join(problems), call=result.call)
    return Coverage(
        present_ids=[i for i in ids if i in present],
        missing_ids=[i for i in ids if i not in present],
        must_not_include_hits=[text for i, text in traps.items() if i in hits],
    )
