"""The evaluation gate: does a run of the test set pass?

Pure rules: no database, no files, no model. ``measures`` and ``compare`` say how each limit
turned out, and both the gate's answer and the report are made from them, so they cannot disagree.

Whatever was not measured counts against a run. Nothing here may turn a gap into a pass.
"""

import math
from collections.abc import Sequence
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field

from pdfsum.evals.thresholds import Thresholds

GATE_PROVIDER = "anthropic"
_PLACES = 9
"""Values are compared after rounding to this many places, so that 4.6 - 4.5 is exactly 0.1."""

NOT_RUN = "not_run"
CheckStatus = Literal["pass", "fail", "unverifiable", "not_run"]


class CaseResult(BaseModel):
    """What was measured for one case. None or ``not_run``: it never got that far."""

    case_id: str
    reviewed: bool
    """True if a person has checked the answer key. Only such cases count."""
    format: CheckStatus
    numbers: CheckStatus
    tone: CheckStatus
    faithfulness: int | None = Field(ge=1, le=5)
    coverage: float | None = Field(ge=0, le=1)
    must_not_include_hits: int = Field(ge=0)
    error: str | None

    @property
    def broken(self) -> bool:
        """True if the case failed, or if any gated value is missing for whatever reason."""
        return (
            self.error is not None
            or self.faithfulness is None
            or self.coverage is None
            or NOT_RUN in (self.format, self.numbers)
        )


class RunAggregate(BaseModel):
    """The measures of a set of cases. None: no case had a value to measure."""

    avg_faithfulness: float | None
    min_faithfulness: int | None
    avg_coverage: float | None
    format_pass_rate: float | None
    numbers_pass_rate: float | None
    """``unverifiable`` results (a PDF without text) are left out."""
    must_not_include_hits: int
    errors: int
    provider: str
    cases: int
    """The cases these measures are made of."""
    cases_attempted: int
    """The cases that were run, reviewed or not."""
    cases_total: int
    """The cases of the manifest."""


class GateResult(NamedTuple):
    passed: bool
    reasons: list[str]
    """Why not, in plain words. Empty when it passed."""


class Measure(NamedTuple):
    """One limit and how the run did."""

    label: str
    limit: str
    result: str
    problem: str | None
    """None when the limit holds."""


class Change(NamedTuple):
    """One measure now and in the last accepted run, on the same cases."""

    label: str
    before: str
    now: str
    max_drop: str
    problem: str | None


def _mean(values: Sequence[float]) -> float | None:
    return math.fsum(values) / len(values) if values else None


def _pass_rate(statuses: Sequence[CheckStatus]) -> float | None:
    return _mean([float(s == "pass") for s in statuses if s in ("pass", "fail")])


def aggregate(
    results: Sequence[CaseResult], *, provider: str, cases_total: int, reviewed: bool = True
) -> RunAggregate:
    """The measures of the reviewed cases (or, with ``reviewed=False``, of the others)."""
    by_id = {result.case_id: result for result in results}
    chosen = [result for result in by_id.values() if result.reviewed is reviewed]
    grades = [result.faithfulness for result in chosen if result.faithfulness is not None]
    return RunAggregate(
        avg_faithfulness=_mean(grades),
        min_faithfulness=min(grades, default=None),
        avg_coverage=_mean([r.coverage for r in chosen if r.coverage is not None]),
        format_pass_rate=_pass_rate([r.format for r in chosen]),
        numbers_pass_rate=_pass_rate([r.numbers for r in chosen]),
        must_not_include_hits=sum(r.must_not_include_hits for r in chosen),
        errors=sum(r.broken for r in chosen),
        provider=provider,
        cases=len(chosen),
        cases_attempted=len(by_id),
        cases_total=cases_total,
    )


def show(value: float | None) -> str:
    """At most four decimals, so that 4.4996 does not read as the limit it missed."""
    return "not measured" if value is None else f"{round(value, 4):g}"


def _percent(value: float | None) -> str:
    return "not measured" if value is None else f"{round(value * 100, 2):g}%"


def _at_least(label: str, value: float | None, limit: float, *, percent: bool = False) -> Measure:
    form = _percent if percent else show
    problem = None
    if value is None:
        problem = f"{label} could not be measured."
    elif round(value, _PLACES) < round(limit, _PLACES):
        problem = f"{label} is {form(value)}; it must be at least {form(limit)}."
    return Measure(label, f"at least {form(limit)}", form(value), problem)


def _exactly_none(label: str, count: int, most: int, problem: str) -> Measure:
    return Measure(
        label,
        "none" if most == 0 else f"at most {most}",
        str(count),
        problem if count > most else None,
    )


def measures(agg: RunAggregate, thresholds: Thresholds) -> list[Measure]:
    """Every limit that does not need an earlier run."""
    not_run = agg.cases_total - agg.cases_attempted
    return [
        Measure(
            "Model provider",
            GATE_PROVIDER,
            agg.provider or "unknown",
            None
            if agg.provider == GATE_PROVIDER
            else f"Cannot pass: only Claude runs count, and this one used "
            f"{agg.provider or 'an unknown provider'}.",
        ),
        Measure(
            "Reviewed cases",
            f"at least {thresholds.min_reviewed_cases}",
            str(agg.cases),
            None
            if agg.cases >= thresholds.min_reviewed_cases
            else f"There are {agg.cases} cases with a checked answer key; at least "
            f"{thresholds.min_reviewed_cases} are needed.",
        ),
        Measure(
            "Cases run",
            f"all {agg.cases_total}",
            str(agg.cases_attempted),
            None
            if not_run == 0
            else f"Only {agg.cases_attempted} of {agg.cases_total} cases were run.",
        ),
        _exactly_none(
            "Reviewed cases with an error",
            agg.errors,
            0,
            f"{agg.errors} reviewed case(s) ended with an error, so they were not fully measured.",
        ),
        _at_least("Average faithfulness", agg.avg_faithfulness, thresholds.avg_faithfulness),
        _at_least("Lowest faithfulness", agg.min_faithfulness, thresholds.min_faithfulness),
        _at_least("Average coverage", agg.avg_coverage, thresholds.avg_coverage),
        _at_least("Format check", agg.format_pass_rate, thresholds.format_pass_rate, percent=True),
        _at_least(
            "Numbers check", agg.numbers_pass_rate, thresholds.numbers_pass_rate, percent=True
        ),
        _exactly_none(
            "Forbidden statements",
            agg.must_not_include_hits,
            thresholds.max_must_not_include_hits,
            f"The summaries say {agg.must_not_include_hits} thing(s) their answer keys forbid.",
        ),
    ]


def compare(now: RunAggregate, before: RunAggregate, thresholds: Thresholds) -> list[Change]:
    """Each measure against the last accepted run. Both must be made from the same cases."""
    drop = thresholds.max_drop
    rows: list[tuple[str, float | None, float | None, float, bool]] = [
        (
            "Average faithfulness",
            now.avg_faithfulness,
            before.avg_faithfulness,
            drop.avg_faithfulness,
            False,
        ),
        (
            "Lowest faithfulness",
            now.min_faithfulness,
            before.min_faithfulness,
            drop.min_faithfulness,
            False,
        ),
        ("Average coverage", now.avg_coverage, before.avg_coverage, drop.avg_coverage, False),
        (
            "Format check",
            now.format_pass_rate,
            before.format_pass_rate,
            drop.format_pass_rate,
            True,
        ),
        (
            "Numbers check",
            now.numbers_pass_rate,
            before.numbers_pass_rate,
            drop.numbers_pass_rate,
            True,
        ),
    ]
    changes = []
    for label, new, old, most, percent in rows:
        form = _percent if percent else show
        problem = None
        if old is not None and new is None:
            problem = f"{label} could not be measured, but the last accepted run has it."
        elif old is not None and new is not None:
            if round(old - new, _PLACES) > round(most, _PLACES):
                problem = (
                    f"{label} is {form(new)}, down from {form(old)} in the last accepted run on "
                    f"the same cases; it may drop by at most {form(most)}."
                )
        changes.append(Change(label, form(old), form(new), form(most), problem))
    return changes


def evaluate_gate(
    agg: RunAggregate,
    baseline: RunAggregate | None,
    thresholds: Thresholds,
    *,
    current_on_shared: RunAggregate | None = None,
) -> GateResult:
    """Pass only if every limit holds.

    ``baseline`` is the last accepted run, on the cases it shares with this one, and
    ``current_on_shared`` is this run on those same cases (default: ``agg``). No baseline: the
    comparison is left out.
    """
    reasons = [m.problem for m in measures(agg, thresholds) if m.problem is not None]
    if baseline is not None:
        changes = compare(current_on_shared or agg, baseline, thresholds)
        reasons += [c.problem for c in changes if c.problem is not None]
    return GateResult(not reasons, reasons)
