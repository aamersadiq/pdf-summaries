from pathlib import Path
from typing import Any

from pdfsum.checks.checks import (
    CheckResult,
    check_tone,
    load_denylist,
    needs_review,
    run_checks,
)
from pdfsum.config import Settings
from pdfsum.summarise.schema import KeyFigure, Section, Summary

ROOT = Path(__file__).resolve().parents[2]
DENYLIST = ["buy", "hold", "strong", "strong buy", "must-own", "attractive"]


def _summary(**overrides: Any) -> Summary:
    data: dict[str, Any] = {
        "headline": "XYZ raises $25m via placement at $0.42",
        "announcement_type": "capital_raising",
        "key_points": ["The placement raised $25m.", "Shares were issued at $0.42.", "c"],
        "key_figures": [KeyFigure(label="Amount raised", value="$25m", page=1)],
        "sections": [],
        "is_scanned_or_unreadable": False,
    }
    data.update(overrides)
    return Summary(**data)


def _tone(summary: Summary, source: str = "") -> CheckResult:
    return check_tone(summary, source, DENYLIST)


def test_tone_passes_clean_summary() -> None:
    result = _tone(_summary())
    assert result.name == "tone"
    assert result.status == "pass"
    assert result.details["words"] == []


def test_tone_flags_attractive() -> None:
    result = _tone(_summary(key_points=["An Attractive entry price.", "b", "c"]))
    assert result.status == "fail"
    assert result.details["words"] == ["attractive"]


def test_tone_allows_word_present_in_source() -> None:
    summary = _summary(key_points=["A strong result.", "b", "c"])
    assert _tone(summary, "The company reported a strong result.").status == "pass"
    assert _tone(summary, "The company reported a result.").status == "fail"


def test_source_exception_is_whole_word() -> None:
    summary = _summary(key_points=["A strong result.", "b", "c"])
    assert _tone(summary, "It grew strongly.").status == "fail"


def test_whole_word_only() -> None:
    assert _tone(_summary(key_points=["The holding grew.", "b", "c"])).status == "pass"
    assert _tone(_summary(key_points=["Investors hold.", "b", "c"])).status == "fail"


def test_strongly_is_not_flagged_by_strong() -> None:
    assert _tone(_summary(key_points=["It grew strongly.", "b", "c"])).status == "pass"


def test_hyphenated_phrase_is_flagged() -> None:
    result = _tone(_summary(headline="A Must-Own stock"))
    assert result.details["words"] == ["must-own"]


def test_phrase_matches_only_as_a_whole() -> None:
    result = _tone(_summary(headline="Strong buy rating"))
    assert result.details["words"] == ["buy", "strong", "strong buy"]
    assert _tone(_summary(headline="Strong"), "").details["words"] == ["strong"]


def test_flagged_words_are_unique_sorted_lower_case() -> None:
    summary = _summary(headline="Buy BUY", key_points=["Attractive", "buy", "c"])
    assert _tone(summary).details["words"] == ["attractive", "buy"]


def test_tone_checks_every_text_field() -> None:
    assert _tone(_summary(headline="Buy now")).status == "fail"
    assert (
        _tone(
            _summary(key_figures=[KeyFigure(label="Attractive yield", value="1%", page=1)])
        ).status
        == "fail"
    )
    assert _tone(_summary(sections=[Section(title="Buy", points=["x"])])).status == "fail"
    assert _tone(_summary(sections=[Section(title="T", points=["hold on"])])).status == "fail"


def test_needs_review_only_on_fail() -> None:
    unverifiable = CheckResult("numbers", "unverifiable", {"missing": []})
    ok = CheckResult("format", "pass", {"problems": []})
    bad = CheckResult("tone", "fail", {"words": ["buy"]})
    assert not needs_review([unverifiable])
    assert not needs_review([ok, unverifiable])
    assert needs_review([ok, unverifiable, bad])
    assert not needs_review([])


def test_load_denylist_ignores_comments_and_blank_lines(tmp_path: Path) -> None:
    path = tmp_path / "deny.txt"
    path.write_text("# a comment\n\nBuy\n  strong buy  \n# another\nmust-own\n", encoding="utf-8")
    assert load_denylist(path) == ["buy", "strong buy", "must-own"]


def test_default_denylist_file_loads() -> None:
    words = load_denylist(ROOT / Settings(_env_file=None).tone_denylist_file)
    for expected in ("buy", "sell", "hold", "strong buy", "must-own", "strong", "significant"):
        assert expected in words


def _settings(tmp_path: Path, words: str = "buy\n") -> Settings:
    path = tmp_path / "deny.txt"
    path.write_text(words, encoding="utf-8")
    return Settings(_env_file=None, tone_denylist_file=path)


def test_run_checks_returns_three_results_in_order(tmp_path: Path) -> None:
    texts = ["XYZ placement of $25m at $0.42. The placement raised $25m. Shares at $0.42."]
    results = run_checks(_summary(), 1, texts, _settings(tmp_path))
    assert [r.name for r in results] == ["format", "numbers", "tone"]
    assert [r.status for r in results] == ["pass", "pass", "pass"]
    assert not needs_review(results)


def test_run_checks_reports_a_bad_summary(tmp_path: Path) -> None:
    texts = ["XYZ placement of $25m at $0.42."]
    bad = _summary(headline="Buy XYZ, raising $99m", key_points=["a"])
    results = run_checks(bad, 1, texts, _settings(tmp_path))
    assert [r.name for r in results] == ["format", "numbers", "tone"]
    assert [r.status for r in results] == ["fail", "fail", "fail"]
    assert needs_review(results)


def test_run_checks_uses_a_given_denylist_without_reading_the_file(tmp_path: Path) -> None:
    texts = ["XYZ placement of $25m at $0.42."]
    summary = _summary(headline="Buy XYZ raising $25m")
    settings = Settings(_env_file=None, tone_denylist_file=tmp_path / "missing.txt")
    assert run_checks(summary, 1, texts, settings, ["buy"])[2].status == "fail"
    assert run_checks(summary, 1, texts, settings, ["sell"])[2].status == "pass"


def test_run_checks_uses_the_file_each_call_when_no_denylist_is_given(tmp_path: Path) -> None:
    texts = ["XYZ placement of $25m at $0.42."]
    summary = _summary(headline="Buy XYZ raising $25m")
    assert run_checks(summary, 1, texts, _settings(tmp_path, "buy\n"))[2].status == "fail"
    assert run_checks(summary, 1, texts, _settings(tmp_path, "sell\n"))[2].status == "pass"
