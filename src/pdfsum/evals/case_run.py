"""One case of the test set: summarise its PDF, check the summary and have it judged.

This is the worker's own summariser and checks, without the worker: nothing is written to
``documents``, so a test summary can never be published or reach the review queue.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NamedTuple

import structlog
from pydantic import BaseModel

from pdfsum.checks.checks import CheckResult, describe, run_checks
from pdfsum.config import Settings
from pdfsum.db.eval_runs import ERROR, ResultRow
from pdfsum.evals.baseline import CaseKey
from pdfsum.evals.budget import Budget, BudgetReached
from pdfsum.evals.cases import EvalCase, Facts, facts_sha256, item_id, verify_dataset
from pdfsum.evals.gate import NOT_RUN, CaseResult, CheckStatus
from pdfsum.evals.judge import Coverage, Faithfulness, judge_coverage, judge_faithfulness
from pdfsum.evals.online import FAITHFULNESS, describe_unsupported
from pdfsum.llm.base import (
    LLMClient,
    LLMError,
    LLMResult,
    PermanentLLMError,
    SchemaError,
)
from pdfsum.llm.costs import Prices, cost_usd
from pdfsum.pdf.tools import PdfUnreadable, page_texts
from pdfsum.summarise.schema import Summary
from pdfsum.summarise.summariser import CallRecord, summarise_document
from pdfsum.tracing.tracer import Experiment, GenerationHandle, TraceHandle, Tracer

_MAX_REASON = 300

log = structlog.get_logger(__name__)


class Models(NamedTuple):
    """Who summarises and who judges."""

    summary: LLMClient
    summary_model: str
    judge: LLMClient
    judge_model: str

    @property
    def provider(self) -> str:
        """Asked of the clients that make the calls, not of a setting: the gate rests on it."""
        names = dict.fromkeys((self.summary.provider, self.judge.provider))
        return "+".join(names)


class CaseToRun(NamedTuple):
    case: EvalCase
    facts: Facts | None
    """None: the case has no answer key yet, so its coverage cannot be measured."""

    @property
    def reviewed(self) -> bool:
        return self.facts is not None and self.facts.reviewed

    @property
    def key(self) -> CaseKey:
        return CaseKey(
            case_id=self.case.case_id,
            reviewed=self.reviewed,
            pdf_sha256=self.case.sha256,
            facts_sha256=None if self.facts is None else facts_sha256(self.facts),
        )


@dataclass
class CaseRun:
    """What happened to one case so far. It is filled in step by step, so nothing is lost."""

    to_run: CaseToRun
    checks: list[CheckResult] = field(default_factory=list)
    grade: Faithfulness | None = None
    coverage: Coverage | None = None
    error: str | None = None
    stopped: bool = False
    """The spending limit was reached before the case was done."""
    summary_calls: list[CallRecord] = field(default_factory=list)
    judge_calls: list[CallRecord] = field(default_factory=list)
    seconds: float = 0

    @property
    def case_id(self) -> str:
        return self.to_run.case.case_id

    @property
    def result(self) -> CaseResult:
        status: dict[str, CheckStatus] = {check.name: check.status for check in self.checks}
        return CaseResult(
            case_id=self.case_id,
            reviewed=self.to_run.reviewed,
            format=status.get("format", NOT_RUN),
            numbers=status.get("numbers", NOT_RUN),
            tone=status.get("tone", NOT_RUN),
            faithfulness=None if self.grade is None else self.grade.faithfulness,
            coverage=None if self.coverage is None else self.coverage.coverage,
            must_not_include_hits=(
                0 if self.coverage is None else len(self.coverage.must_not_include_hits)
            ),
            error=self.error,
        )

    @property
    def missing_facts(self) -> list[str]:
        """The facts the summary lacks, in the answer key's words."""
        if self.coverage is None or self.to_run.facts is None:
            return []
        missing = set(self.coverage.missing_ids)
        return [item.fact for item in self.to_run.facts.must_include if item.id in missing]

    def rows(self, min_faithfulness: int) -> list[ResultRow]:
        """What was measured, as ``eval_results`` rows."""
        rows = [
            ResultRow(
                check.name,
                None,
                None if check.status == "unverifiable" else check.status == "pass",
                {"status": check.status, **check.details},
            )
            for check in self.checks
        ]
        if self.grade is not None:
            score = self.grade.faithfulness
            details = self.grade.model_dump(exclude={"faithfulness"})
            rows.append(ResultRow(FAITHFULNESS, score, score >= min_faithfulness, details))
        if self.coverage is not None:
            hits = self.coverage.must_not_include_hits
            rows += [
                ResultRow(
                    "coverage",
                    self.coverage.coverage,
                    None,  # the limit is on the average, not on one case
                    self.coverage.model_dump(include={"present_ids", "missing_ids"}),
                ),
                ResultRow("must_not_include_hits", len(hits), not hits, {"hits": hits}),
            ]
        if self.error is not None:
            rows.append(ResultRow(ERROR, None, False, {"reason": self.error}))
        return rows


class CaseProblem(Exception):
    """The case cannot be run. The message says why."""


def explain(exc: Exception) -> str:
    """Why a case failed, in plain words.

    Only errors whose text we know are quoted: the report must never hold a secret.
    """
    if isinstance(exc, PermanentLLMError) and exc.reason == "too_large":
        return "the PDF is too large for one request to this provider, so it cannot be graded."
    if isinstance(exc, SchemaError):
        text = f"the judge's answer was not usable twice: {exc.error}"
    elif isinstance(exc, LLMError):
        text = f"the model call failed: {exc}"
    elif isinstance(exc, CaseProblem | PdfUnreadable):
        text = str(exc)
    else:
        text = f"unexpected error ({type(exc).__name__}); the log has the details"
    line = " ".join(text.split())
    return line if len(line) <= _MAX_REASON else line[: _MAX_REASON - 3] + "..."


class CaseRunner:
    """Runs cases one at a time with the same models, settings and budget."""

    def __init__(
        self,
        settings: Settings,
        models: Models,
        budget: Budget,
        prices: Prices,
        denylist: list[str],
        tracer: Tracer,
        experiment: Experiment,
    ) -> None:
        self._settings = settings
        self._models = models
        self._budget = budget
        self._prices = prices
        self._denylist = denylist
        self._tracer = tracer
        self._experiment = experiment

    def run(self, run: CaseRun) -> None:
        """Fill in ``run``. An ordinary failure ends up in ``run.error``; it is not raised."""
        case, facts = run.to_run
        started = time.monotonic()
        with (
            structlog.contextvars.bound_contextvars(case_id=case.case_id),
            self._tracer.eval_case_trace(
                experiment=self._experiment,
                case_id=case.case_id,
                item_id=item_id(case.case_id),
                item_input=case.model_dump(include={"case_id", "filename", "sha256", "pages"}),
                expected_output=None if facts is None else facts.model_dump(),
                reviewed=run.to_run.reviewed,
                provider=self._models.provider,
                model=self._models.summary_model,
                prompt_version=self._settings.prompt_version,
                sha256=case.sha256,
            ) as trace,
        ):
            try:
                summary = self._measure(run, trace)
            except BudgetReached:
                run.stopped = True
                trace.finish("stopped", error="the spending limit of the run was reached")
            except Exception as exc:
                run.error = explain(exc)
                if isinstance(exc, LLMError | SchemaError | CaseProblem | PdfUnreadable):
                    log.warning("eval_case_failed", error=run.error)
                else:
                    log.exception("eval_case_crashed")
                trace.finish("failed", error=run.error)
            else:
                trace.finish("evaluated", output=summary.model_dump())
            if trace.trace_id is not None:
                self._post_scores(run, trace.trace_id)
        run.seconds = time.monotonic() - started

    def _measure(self, run: CaseRun, trace: TraceHandle) -> Summary:
        case, facts = run.to_run
        settings, models = self._settings, self._models
        path = settings.eval_dataset_dir / case.filename
        # Again, although it was checked before the run: the result is stored under this hash.
        if problems := verify_dataset([case], settings.eval_dataset_dir):
            raise CaseProblem(problems[0])
        texts = page_texts(path)
        n_pages = len(texts)
        trace.update(page_count=n_pages)
        if not models.judge.fits_single_request(path, n_pages):
            # Asked first: the judge needs the whole PDF, so a summary would be wasted money.
            raise PermanentLLMError("too_large")

        with trace.span("summarise") as step:
            try:
                outcome = summarise_document(
                    path,
                    n_pages,
                    models.summary,
                    models.summary_model,
                    settings,
                    on_progress=self._budget.check,
                    trace=step,
                    prices=self._prices,
                )
            except BaseException as exc:
                run.summary_calls = getattr(exc, "calls", [])
                raise
        run.summary_calls = outcome.calls

        with trace.span("checks") as step:
            run.checks = run_checks(outcome.summary, n_pages, texts, settings, self._denylist)
            step.update(**{check.name: check.status for check in run.checks})

        run.grade = self._judged(
            run,
            trace,
            "judge faithfulness",
            (1, n_pages),
            lambda before_call: judge_faithfulness(
                models.judge,
                models.judge_model,
                path,
                n_pages,
                outcome.summary,
                prompt_version=settings.judge_prompt_version,
                prompts_dir=settings.prompts_dir,
                before_call=before_call,
            ),
        )
        if facts is not None:
            run.coverage = self._judged(
                run,
                trace,
                "judge coverage",
                None,
                lambda before_call: judge_coverage(
                    models.judge,
                    models.judge_model,
                    outcome.summary,
                    facts,
                    prompt_version=settings.judge_prompt_version,
                    prompts_dir=settings.prompts_dir,
                    before_call=before_call,
                ),
            )
        return outcome.summary

    def _judged[R: BaseModel](
        self,
        run: CaseRun,
        trace: TraceHandle,
        name: str,
        pages: tuple[int, int] | None,
        ask: Callable[[Callable[[str], None]], LLMResult[R]],
    ) -> R:
        """One question to the judge; an unusable answer is asked for once more."""
        for attempt in (1, 2):
            self._budget.check()
            started: list[GenerationHandle] = []

            def before_call(
                prompt: str, started: list[GenerationHandle] = started, attempt: int = attempt
            ) -> None:
                started.append(
                    trace.generation(
                        name,
                        model=self._models.judge_model,
                        prompt=prompt,
                        pages=pages,
                        kind="judge",
                        prompt_version=self._settings.judge_prompt_version,
                        **{"try": attempt},
                    )
                )

            try:
                result = ask(before_call)
            except Exception as exc:
                if started:  # otherwise no call was made
                    self._judge_failed(run, started[0], pages, exc)
                if isinstance(exc, SchemaError) and attempt == 1:
                    continue
                raise
            started[0].succeed(
                result,
                cost_usd(result.model, result.usage, self._prices, provider=result.provider),
            )
            run.judge_calls.append(self._record(started[0], pages)._replace(result=result))
            return result.parsed
        raise AssertionError("unreachable")  # pragma: no cover

    def _judge_failed(
        self,
        run: CaseRun,
        generation: GenerationHandle,
        pages: tuple[int, int] | None,
        exc: Exception,
    ) -> None:
        schema = exc if isinstance(exc, SchemaError) else None
        used = schema.call if schema else None
        error_type = type(exc).__name__
        generation.fail(
            str(exc),
            error_type,
            output=schema.raw if schema else None,
            call=used,
            cost_usd=cost_usd(used.model, used.usage, self._prices, provider=used.provider)
            if used
            else None,
        )
        run.judge_calls.append(
            self._record(generation, pages)._replace(
                error=str(exc), error_type=error_type, failed_call=used
            )
        )

    def _record(self, generation: GenerationHandle, pages: tuple[int, int] | None) -> CallRecord:
        return CallRecord(
            "judge",
            None,
            pages,
            None,
            None,
            model=self._models.judge_model,
            trace_id=generation.trace_id,
            observation_id=generation.observation_id,
        )

    def _post_scores(self, run: CaseRun, trace_id: str) -> None:
        """Show what was measured on the case's trace. The database gets it separately."""
        scores: list[tuple[str, float | str | bool, str | None]] = [
            (
                check.name,
                check.status if check.name == "numbers" else check.status == "pass",
                describe(check),
            )
            for check in run.checks
        ]
        if run.grade is not None:
            comment = describe_unsupported(run.grade.unsupported_claims)
            scores.append((FAITHFULNESS, float(run.grade.faithfulness), comment))
        if run.coverage is not None:
            missing, hits = run.missing_facts, run.coverage.must_not_include_hits
            scores += [
                (
                    "coverage",
                    run.coverage.coverage,
                    f"Missing: {'; '.join(missing)}" if missing else None,
                ),
                ("must_not_include_hits", float(len(hits)), "; ".join(hits) or None),
            ]
        try:
            for name, value, comment in scores:
                self._tracer.score(trace_id=trace_id, name=name, value=value, comment=comment)
        except Exception as exc:
            log.warning("scores_not_posted", error=f"{type(exc).__name__}: {exc}")
