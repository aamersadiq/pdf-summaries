"""The gate: pure rules, no database and no model."""

from pathlib import Path
from typing import Any

import pytest

from pdfsum.evals.gate import CaseResult, RunAggregate, aggregate, evaluate_gate
from pdfsum.evals.thresholds import Thresholds, ThresholdsError, load_thresholds

ROOT = Path(__file__).resolve().parents[2]
THRESHOLDS = load_thresholds(ROOT / "config" / "eval_thresholds.yaml")


def _agg(**changes: Any) -> RunAggregate:
    values: dict[str, Any] = {
        "avg_faithfulness": 4.5,
        "min_faithfulness": 3,
        "avg_coverage": 0.85,
        "format_pass_rate": 0.95,
        "numbers_pass_rate": 1.0,
        "must_not_include_hits": 0,
        "errors": 0,
        "provider": "anthropic",
        "cases": 30,
        "cases_attempted": 30,
        "cases_total": 30,
    }
    return RunAggregate(**{**values, **changes})


def _case(n: int = 1, **changes: Any) -> CaseResult:
    values: dict[str, Any] = {
        "case_id": f"results-{n:03}",
        "reviewed": True,
        "format": "pass",
        "numbers": "pass",
        "tone": "pass",
        "faithfulness": 5,
        "coverage": 1.0,
        "must_not_include_hits": 0,
        "error": None,
    }
    return CaseResult(**{**values, **changes})


def _reasons(agg: RunAggregate, baseline: RunAggregate | None = None, **kw: Any) -> str:
    gate = evaluate_gate(agg, baseline, THRESHOLDS, **kw)
    assert gate.passed is (not gate.reasons)
    return " | ".join(gate.reasons)


def test_the_thresholds_file_holds_the_agreed_limits() -> None:
    assert THRESHOLDS.min_reviewed_cases == 30
    assert (THRESHOLDS.avg_faithfulness, THRESHOLDS.min_faithfulness) == (4.5, 3)
    assert THRESHOLDS.avg_coverage == 0.85
    assert (THRESHOLDS.format_pass_rate, THRESHOLDS.numbers_pass_rate) == (0.95, 1.0)
    assert THRESHOLDS.max_must_not_include_hits == 0
    drop = THRESHOLDS.max_drop
    assert (drop.avg_faithfulness, drop.avg_coverage) == (0.1, 0.02)


def test_passes_at_exact_thresholds() -> None:
    assert _reasons(_agg()) == ""


def test_fails_avg_faithfulness_449() -> None:
    assert "4.49" in _reasons(_agg(avg_faithfulness=4.49))


def test_fails_any_case_below_3() -> None:
    assert "owest faithfulness" in _reasons(_agg(min_faithfulness=2))


def test_fails_coverage_084() -> None:
    assert "0.84" in _reasons(_agg(avg_coverage=0.84))


def test_fails_any_numbers_fail() -> None:
    results = [_case(n) for n in range(1, 30)] + [_case(30, numbers="fail")]
    agg = aggregate(results, provider="anthropic", cases_total=30)
    assert "umbers" in _reasons(agg)


@pytest.mark.parametrize("failed, ok", [(1, True), (2, False)])
def test_one_long_headline_in_33_does_not_fail_the_run(failed: int, ok: bool) -> None:
    cases = [_case(n, format="fail" if n <= failed else "pass") for n in range(1, 34)]
    reasons = _reasons(aggregate(cases, provider="anthropic", cases_total=33))
    assert reasons == ("" if ok else "Format check is 93.94%; it must be at least 95%.")


def test_tone_is_not_gated() -> None:
    results = [_case(n, tone="fail") for n in range(1, 31)]
    assert _reasons(aggregate(results, provider="anthropic", cases_total=30)) == ""


def test_unverifiable_excluded_from_numbers_rate() -> None:
    results = [_case(1), _case(2, numbers="unverifiable")]
    agg = aggregate(results, provider="anthropic", cases_total=2)
    assert agg.numbers_pass_rate == 1.0
    results.append(_case(3, numbers="fail"))
    assert aggregate(results, provider="anthropic", cases_total=3).numbers_pass_rate == 0.5


def test_fails_must_not_include_hit() -> None:
    assert "1" in _reasons(_agg(must_not_include_hits=1))


@pytest.mark.parametrize(
    ("before", "now", "passes"),
    [
        ({"avg_faithfulness": 4.7}, {"avg_faithfulness": 4.6}, True),
        ({"avg_faithfulness": 4.71}, {"avg_faithfulness": 4.6}, False),
        ({"avg_faithfulness": 4.5}, {"avg_faithfulness": 4.9}, True),
        ({"avg_coverage": 0.9}, {"avg_coverage": 0.88}, True),
        ({"avg_coverage": 0.901}, {"avg_coverage": 0.88}, False),
        ({"min_faithfulness": 4}, {"min_faithfulness": 3}, False),
        # The baseline could not measure it, so there is nothing to compare.
        ({"numbers_pass_rate": None}, {"numbers_pass_rate": 1.0}, True),
    ],
)
def test_fails_worse_than_baseline_by_more_than_tolerance(
    before: dict[str, Any], now: dict[str, Any], passes: bool
) -> None:
    reasons = _reasons(_agg(**now), _agg(**before))
    assert (reasons == "") is passes, reasons


def test_the_comparison_uses_the_shared_cases_and_the_limits_all_cases() -> None:
    shared = _agg(avg_faithfulness=4.2, cases=5)
    assert _reasons(_agg(), _agg(avg_faithfulness=4.3), current_on_shared=shared) == ""
    worse = _reasons(_agg(), _agg(avg_faithfulness=4.4), current_on_shared=shared)
    assert "last accepted run" in worse


def test_a_measure_lost_since_the_baseline_fails() -> None:
    shared = _agg(avg_coverage=None)
    assert "overage" in _reasons(_agg(), _agg(), current_on_shared=shared)


@pytest.mark.parametrize("provider", ["ollama", "fake", "anthropic+ollama", ""])
def test_ollama_never_passes(provider: str) -> None:
    assert "only Claude runs count" in _reasons(_agg(provider=provider))


def test_errors_fail_gate() -> None:
    assert "error" in _reasons(_agg(errors=1))


def test_too_few_reviewed_cases_fail() -> None:
    assert "30" in _reasons(_agg(cases=29))


def test_a_case_that_was_not_run_fails() -> None:
    assert "29 of 30" in _reasons(_agg(cases_total=30, cases_attempted=29, cases=30))


@pytest.mark.parametrize(
    "name",
    [
        "avg_faithfulness",
        "min_faithfulness",
        "avg_coverage",
        "format_pass_rate",
        "numbers_pass_rate",
    ],
)
def test_a_value_that_could_not_be_measured_fails(name: str) -> None:
    assert "could not be measured" in _reasons(_agg(**{name: None}))


@pytest.mark.parametrize("results", [[], [_case(reviewed=False)]])
def test_no_reviewed_cases_is_a_fail_not_a_crash(results: list[CaseResult]) -> None:
    agg = aggregate(results, provider="anthropic", cases_total=len(results))
    assert agg.cases == 0 and agg.avg_faithfulness is None and agg.avg_coverage is None
    assert not evaluate_gate(agg, None, THRESHOLDS).passed


def test_unreviewed_cases_never_help_or_hurt() -> None:
    reviewed = [_case(n, faithfulness=4) for n in range(1, 4)]
    bad = _case(8, reviewed=False, faithfulness=1, coverage=0.0, format="fail", error="broken")
    good = _case(9, reviewed=False)
    agg = aggregate([*reviewed, bad, good], provider="anthropic", cases_total=5)
    assert (agg.cases, agg.errors, agg.cases_attempted) == (3, 0, 5)
    assert (agg.avg_faithfulness, agg.format_pass_rate) == (4.0, 1.0)
    apart = aggregate([*reviewed, bad, good], provider="anthropic", cases_total=5, reviewed=False)
    assert (apart.cases, apart.errors, apart.min_faithfulness) == (2, 1, 1)


@pytest.mark.parametrize(
    "gap",
    [{"faithfulness": None}, {"coverage": None}, {"format": "not_run"}, {"numbers": "not_run"}],
)
def test_a_reviewed_case_with_a_missing_result_is_an_error(gap: dict[str, Any]) -> None:
    agg = aggregate([_case(1), _case(2, **gap)], provider="anthropic", cases_total=2)
    assert agg.errors == 1


def test_a_case_given_twice_is_one_attempt() -> None:
    agg = aggregate([_case(1), _case(1)], provider="anthropic", cases_total=2)
    assert agg.cases_attempted == 1 and agg.cases == 1


def test_floating_point_does_not_move_the_limits() -> None:
    # The sum of these is 8.499999999999998 in floating point.
    coverages = [0.7, 1.0, 0.8, 0.9, 0.85, 0.75, 0.95, 0.6, 1.0, 0.95]
    results = [_case(n, coverage=c) for n, c in enumerate(coverages)]
    agg = aggregate(results, provider="anthropic", cases_total=10)
    assert "overage" not in _reasons(agg)
    assert "overage" in _reasons(_agg(avg_coverage=0.849999))


BASE = (ROOT / "config" / "eval_thresholds.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        "a: [",
        BASE.replace("avg_coverage: 0.85", ""),
        BASE.replace("avg_coverage: 0.85", "avg_coverage: 85"),
        BASE.replace("avg_coverage: 0.85", "avg_coverage: .nan"),
        BASE.replace("min_reviewed_cases: 30", "min_reviewed_cases: 0"),
        BASE.replace("max_cost_usd: 20", "max_cost_usd: 0"),
        BASE.replace("max_cost_usd: 20", "max_cost_usd: .inf"),
        BASE + "\nmin_coverge: 1\n",
        BASE.replace("min_reviewed_cases: 30", "min_reviewed_cases: yes"),
        BASE.replace("min_reviewed_cases: 30", 'min_reviewed_cases: "30"'),
        BASE.replace("min_reviewed_cases: 30", "min_reviewed_cases: 30.0"),
        BASE.replace("min_reviewed_cases: 30", "min_reviewed_cases: 030"),
        BASE.replace("min_reviewed_cases: 30", "min_reviewed_cases: 0x1E"),
        BASE.replace("min_reviewed_cases: 30", "min_reviewed_cases: 1:30"),
        BASE.replace("min_reviewed_cases: 30", "min_reviewed_cases: -1"),
        BASE.replace("avg_coverage: 0.85", "avg_coverage: no"),
        BASE.replace("avg_coverage: 0.85", "avg_coverage: 00.85"),
        BASE.replace("avg_coverage: 0.85", "avg_coverage: -0.1"),
        BASE.replace("format_pass_rate: 0.95", "format_pass_rate: 1.1"),
        BASE.replace("avg_faithfulness: 4.5", "avg_faithfulness: 0.9"),
        BASE.replace("avg_faithfulness: 4.5", "avg_faithfulness: 5.1"),
        BASE.replace("min_faithfulness: 3 ", "min_faithfulness: 6 "),
        BASE.replace("max_must_not_include_hits: 0", "max_must_not_include_hits: yes"),
        BASE.replace("max_must_not_include_hits: 0", "max_must_not_include_hits: -1"),
        BASE.replace("  avg_coverage: 0.02", "  avg_coverage: -0.02"),
        BASE.replace("  avg_coverage: 0.02", "  avg_coverage: yes"),
        BASE.replace("  avg_coverage: 0.02", "  avg_coverage: .inf"),
        BASE.replace("  avg_coverage: 0.02", "  avg_coverage: 2"),
        BASE.replace("  avg_coverage: 0.02", "  avg_coverage: 0.02\n  avg_coverage: 1"),
        BASE + "\navg_faithfulness: 1\n",
        BASE + "\n'avg_faithfulness': 1\n",
        BASE.replace("avg_coverage: 0.85", "<<: {avg_coverage: 0.85, avg_coverage: 0.0}"),
        BASE.replace("avg_coverage: 0.85", "<<: {avg_coverage: 0.85}"),
        BASE.replace("avg_coverage: 0.85", "!!merge x: {avg_coverage: 0.85, avg_coverage: 0.0}"),
        BASE + "\n[1, 2]: 3\n",
        BASE + "\n? {a: 1}\n: 3\n",
        BASE.replace("max_cost_usd: 20", "max_cost_usd: " + "9" * 5000),
        BASE.replace("max_cost_usd: 20", "max_cost_usd: " + "9" * 400),
        BASE.replace("max_cost_usd: 20", "max_cost_usd: !!timestamp x"),
        BASE.replace("max_cost_usd: 20", "max_cost_usd: " + "[" * 5000),
    ],
)
def test_a_wrong_thresholds_file_is_refused(tmp_path: Path, text: str) -> None:
    assert text != BASE  # the change was made
    path = tmp_path / "t.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ThresholdsError, match=r"t\.yaml") as info:
        load_thresholds(path)
    assert len(str(info.value)) < 1500  # to be read by a person


def test_a_missing_thresholds_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ThresholdsError):
        load_thresholds(tmp_path / "none.yaml")


def test_thresholds_survive_json() -> None:
    assert Thresholds.model_validate_json(THRESHOLDS.model_dump_json()) == THRESHOLDS


def test_a_whole_number_is_fine_for_an_average(tmp_path: Path) -> None:
    path = tmp_path / "t.yaml"
    path.write_text(BASE.replace("avg_faithfulness: 4.5", "avg_faithfulness: 4"), encoding="utf-8")
    assert load_thresholds(path).avg_faithfulness == 4
