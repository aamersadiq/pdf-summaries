"""A small test set, scripted models and a tracer that remembers, for the eval-run tests."""

import hashlib
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from tests.fixtures.pdfs import make_text_pdf

from pdfsum.config import Settings
from pdfsum.evals.case_run import CaseToRun, Models
from pdfsum.evals.cases import EvalCase, FactItem, Facts
from pdfsum.evals.judge import CoverageAnswer, Faithfulness
from pdfsum.evals.thresholds import Thresholds, load_thresholds
from pdfsum.llm.base import CallMeta, LLMResult, SchemaError, Usage
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.summarise.schema import Summary
from pdfsum.tracing.tracer import Experiment, NoopHandle, NoopTracer, TraceHandle

ROOT = Path(__file__).resolve().parents[2]
SONNET, OPUS = "claude-sonnet-5-5", "claude-opus-5-5"
PAGE = "Revenue was $5m. Profit was $1m. No dividend."
THRESHOLDS = load_thresholds(ROOT / "config" / "eval_thresholds.yaml")

Step = BaseModel | LLMResult[Any] | Exception


def thresholds(reviewed: int) -> Thresholds:
    """The real limits, but satisfied with a few cases."""
    return THRESHOLDS.model_copy(update={"min_reviewed_cases": reviewed})


def make_settings(folder: Path) -> Settings:
    (folder / "dataset").mkdir(exist_ok=True)
    return Settings(
        _env_file=None,
        eval_dataset_dir=folder / "dataset",
        prompts_dir=ROOT / "prompts",
        prices_file=ROOT / "config" / "prices.yaml",
        tone_denylist_file=ROOT / "config" / "tone_denylist.txt",
        input_dir=folder / "none",
        processed_dir=folder / "none",
        failed_dir=folder / "none",
    )


def make_case(
    settings: Settings, number: int, *, reviewed: bool | None = True, pages: int = 1
) -> CaseToRun:
    """``reviewed=None``: the case has no answer key."""
    case_id = f"results-{number:03}"
    path = settings.eval_dataset_dir / f"{case_id}.pdf"
    make_text_pdf(path, [f"{PAGE} Note number {number}."] * pages)
    case = EvalCase(
        case_id=case_id,
        filename=path.name,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        kind="results",
        pages=pages,
    )
    if reviewed is None:
        return CaseToRun(case, None)
    facts = Facts(
        case_id=case_id,
        reviewed=reviewed,
        must_include=[
            FactItem(id="revenue", fact="Revenue was $5m", figures=["$5m"]),
            FactItem(id="dividend", fact="No dividend was declared", figures=[]),
        ],
        must_not_include=["A dividend was paid"],
    )
    return CaseToRun(case, facts)


def paid(answer: BaseModel, model: str, tokens: int = 1000) -> LLMResult[Any]:
    return LLMResult(
        parsed=answer,
        raw=answer.model_dump_json(),
        usage=Usage(tokens, 0, 0),
        latency_ms=5,
        model=model,
        provider="anthropic",
        request_id="req_1",
    )


def summary(points: list[str] | None = None, *, tokens: int = 1000) -> LLMResult[Any]:
    parsed = Summary(
        headline="ABC half-year result",
        announcement_type="results",
        key_points=points or ["Revenue was $5m.", "Profit was $1m.", "No dividend."],
        key_figures=[],
        sections=[],
        is_scanned_or_unreadable=False,
    )
    return paid(parsed, SONNET, tokens)


def grade(score: int = 5, claims: list[str] | None = None) -> LLMResult[Any]:
    answer = Faithfulness(
        unsupported_claims=claims or [], tone_issues=[], notes="ok", faithfulness=score
    )
    return paid(answer, OPUS)


def cover(missing: Sequence[str] = (), hits: Sequence[str] = ()) -> LLMResult[Any]:
    present = [i for i in ("revenue", "dividend") if i not in missing]
    answer = CoverageAnswer(
        present_ids=present, missing_ids=list(missing), must_not_include_hits=list(hits)
    )
    return paid(answer, OPUS)


def bad_answer(model: str = OPUS) -> SchemaError:
    used = CallMeta(Usage(1000, 0, 0), model, "anthropic", 5, "req_bad")
    return SchemaError("{oops", "not JSON", call=used)


class ScriptedModels:
    """Two scripted clients that say they are ``provider``."""

    def __init__(
        self,
        summaries: Sequence[Step],
        judgements: Sequence[Step],
        *,
        provider: str = "anthropic",
        max_pages: int = 100,
    ) -> None:
        self.summary = FakeLLMClient(summaries, max_pages=max_pages)
        self.judge = FakeLLMClient(judgements, max_pages=max_pages)
        self.summary.provider = self.judge.provider = provider

    @property
    def models(self) -> Models:
        return Models(self.summary, SONNET, self.judge, OPUS)

    @property
    def calls(self) -> int:
        return len(self.summary.calls) + len(self.judge.calls)


def good_models(cases: int, **kw: Any) -> ScriptedModels:
    return ScriptedModels([summary()] * cases, [grade(), cover()] * cases, **kw)


class _Handle(NoopHandle):
    def __init__(self, trace_id: str, outcomes: list[str]) -> None:
        self.trace_id = trace_id
        self._outcomes = outcomes

    def finish(self, outcome: Any, *, error: str | None = None, output: Any = None) -> None:
        self._outcomes.append(outcome)


class SpyTracer(NoopTracer):
    """Remembers what an eval run sends."""

    enabled = True

    def __init__(self) -> None:
        self.experiments: list[Experiment] = []
        self.traces: list[dict[str, Any]] = []
        self.outcomes: list[str] = []
        self.scores: list[tuple[str, str, Any, str | None]] = []
        self.run_scores: list[tuple[str, str, bool, str | None]] = []

    def experiment(
        self, *, dataset: str, experiment_id: str, name: str, metadata: dict[str, str]
    ) -> Experiment:
        self.experiments.append(Experiment(experiment_id, name, dataset, metadata))
        return self.experiments[-1]

    def eval_case_trace(self, **values: Any) -> AbstractContextManager[TraceHandle]:
        self.traces.append(values)
        return nullcontext(_Handle(f"{len(self.traces):032x}", self.outcomes))

    def score(
        self, *, trace_id: str, name: str, value: float | str | bool, comment: str | None = None
    ) -> None:
        self.scores.append((trace_id, name, value, comment))

    def score_experiment(
        self, experiment: Experiment, *, name: str, value: bool, comment: str | None = None
    ) -> None:
        self.run_scores.append((experiment.id, name, value, comment))


class BrokenTracer(NoopTracer):
    """Its scores raise, which a tracer must never do. The run must not mind."""

    def eval_case_trace(self, **values: Any) -> AbstractContextManager[TraceHandle]:
        handle = _Handle("a" * 32, [])
        return nullcontext(handle)

    def score(self, **values: Any) -> None:
        raise RuntimeError("langfuse is broken")

    def score_experiment(self, experiment: Experiment, **values: Any) -> None:
        raise RuntimeError("langfuse is broken")
