from pathlib import Path
from typing import Any

import pytest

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
    for expected in ("a buy", "should sell", "strong buy", "must-own", "strong", "significant"):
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


# --- buy, sell and hold only as advice (user decision 2026-12-26) ---


def _real(text: str, source: str = "") -> list[str]:
    """The words that the shipped deny-list flags in ``text``."""
    denylist = load_denylist(ROOT / Settings(_env_file=None).tone_denylist_file)
    words = check_tone(_summary(headline=text), source, denylist).details["words"]
    assert isinstance(words, list)
    return words


@pytest.mark.parametrize(
    "text",
    [
        "The company will buy a mine",
        "The company will sell its Perth office",
        "The company will hold 51% of the project",
        "A buy-back of up to 10% of shares",
        "A sell-down by the founder",
        "An on-market buy-back",
        "The company will hold a meeting",
        "A hold-up at the port",
        "A buy\u2011back with a non-breaking hyphen",
        "A strategy of growth by holding and buying assets",
        "It launched a buy now, pay later product",
        "The buy now, pay later arm grew",
        "Zip's buy now, pay later product grew",
        "Zip's buy now pay later products grew",
        "A leading buy now, pay later provider",
        "Buy now, pay later volumes rose 12%",
        "The largest buy now pay later platform",
        "It sold its buy now pay later business",
        "A buy back program of $20m",
        "A buy back programme of $20m",
        "A buy\u2013back plan",
        "A buy back offer to all holders",
        "A sell down of 5% by the founder",
        "A hold harmless clause",
        "A buy back of up to 10% of shares",
        "A buy\u2013back of up to 10% of shares",
        "A sell down by the founder",
        "A sell\u2013down by the founder",
        "A hold point in the approvals process",
        "A hold harmless agreement",
        "The company will buy back shares",
        "The partner must buy the remaining 20%",
        "ASIC extended the time to hold the annual general meeting",
    ],
)
def test_ordinary_buy_sell_and_hold_pass(text: str) -> None:
    assert _real(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "The shares are a buy",
        "The shares are a buy.",
        "Analysts rate it a hold",
        "Brokers call it a sell",
        "Investors should buy",
        "Investors should sell now",
        "Investors should hold",
        "The broker has a buy rating",
        "The broker keeps its sell rating",
        "The broker keeps its hold rating",
        "One buy recommendation",
        "One sell recommendation",
        "One hold recommendation",
        "Rated buy by brokers",
        "Rated a buy by brokers",
        "Rated sell by brokers",
        "Rated hold by brokers",
        "A strong sell",
        "A buying opportunity",
        "Time to buy",
        "Time to sell",
        "Buy now",
        'The broker has a "Buy" rating',
        "The broker has a \u201cbuy\u201d rating",
        "A buy-rated stock",
        "A sell-rated stock",
        "A hold-rated stock",
        "The broker rates it Buy",
        "The broker rates it sell",
        "The broker rates the stock hold",
        "The broker upgraded the stock to buy",
        "The broker downgraded the shares to sell",
        "Upgraded to buy",
        "Upgraded to hold",
        "Downgraded to sell",
        "Downgraded to hold",
        "It raised its rating to buy",
        "A rating of Buy",
        "A rating of sell",
        "Rating: hold",
        "Recommendation: buy",
        "Rated as buy",
        "Rated as hold",
        "A recommendation to buy",
        "A recommendation to sell",
        "The shares are a good buy",
        "The shares are a must buy",
        "The shares are a good sell",
        "The shares are a good hold",
        "Investors should now buy",
        "Investors should now sell",
        "Investors should not sell",
        "Investors should not buy",
        "Now is the time to hold",
        "The shares are a buy now",
        "The shares are a buy now, analysts say",
        "The broker rated the shares a buy back in May",
        "The broker rated the shares a buy\u2013back in May",
        "The broker rated the shares a sell back in May",
        "The broker had it as a sell down from a buy",
        "The broker rated the shares a sell down in May",
        "The shares are a hold harmless or not",
        "Investors should buy now, pay later stocks",
        "Buy now, pay later stocks",
    ],
)
def test_buy_sell_and_hold_as_advice_fail(text: str) -> None:
    assert _real(text)


def test_advice_that_the_source_gives_too_is_allowed() -> None:
    text = "The broker has a buy rating"
    assert _real(text, "XYZ Research has a buy rating on the shares.") == []
    assert _real(text, "XYZ will buy a mine.") == ["a buy", "buy rating"]


@pytest.mark.parametrize("source", ["A buy-back of shares.", "A buy-\nback of shares."])
def test_a_buy_back_in_the_source_does_not_allow_a_buy(source: str) -> None:
    assert _real("The shares are a buy", source) == ["a buy"]


def test_a_hyphen_after_an_entry() -> None:
    """It joins a phrase to another word, "a buy-back". A one-word entry matches before it."""
    denylist = ["a buy", "strong", "must-own"]

    def flagged(text: str) -> list[str]:
        words = check_tone(_summary(headline=text), "", denylist).details["words"]
        assert isinstance(words, list)
        return words

    assert flagged("A buy-back") == []
    assert flagged("A buy - says the broker") == ["a buy"]
    assert flagged("A strong-performing mine") == ["strong"]
    assert flagged("A must-own-now stock") == ["must-own"]


def test_every_other_entry_is_still_on_the_list() -> None:
    words = load_denylist(ROOT / Settings(_env_file=None).tone_denylist_file)
    others = (
        "attractive compelling undervalued overvalued recommend bargain must-own exciting "
        "outstanding impressive stellar strong significant"
    ).split()
    assert {*others, "strong buy"} <= set(words)
    assert not {"buy", "sell", "hold"} & set(words)
    for word in others:  # alone, and joined to another word: as before
        assert word in _real(f"It is {word}.")
        assert word in _real(f"It is {word}-looking.")


# --- allowed phrases: a line that starts with "!" ---


def _flagged(text: str, denylist: list[str], source: str = "") -> list[str]:
    words = check_tone(_summary(headline=text), source, denylist).details["words"]
    assert isinstance(words, list)
    return words


def test_an_allowed_phrase_is_taken_out_before_matching() -> None:
    denylist = ["a buy", "!a buy back"]
    assert _flagged("A Buy  back of shares", denylist) == []
    assert _flagged("A buy back, and the shares are a buy", denylist) == ["a buy"]
    # Matched like the entries: as a whole, and not when a hyphen joins on another word.
    assert _flagged("A buy backed by brokers", denylist) == ["a buy"]
    assert _flagged("A buy back-office", denylist) == ["a buy"]


def test_the_words_around_an_allowed_phrase_do_not_join_up() -> None:
    assert _flagged("A sold out buy", ["a buy", "!sold out"]) == []


def test_an_allowed_phrase_in_the_source_does_not_allow_the_entry() -> None:
    source = "Zed offers a buy now, pay later product."
    assert _real("The shares are a buy now", source) == ["a buy", "buy now"]


@pytest.mark.parametrize("line", ["!", "!   ", "! -"])
def test_an_empty_allowed_phrase_is_a_clear_error(tmp_path: Path, line: str) -> None:
    path = tmp_path / "deny.txt"
    path.write_text(f"buy\n{line}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2: a phrase must follow the !"):
        load_denylist(path)


def test_allowed_phrases_are_read_with_the_entries(tmp_path: Path) -> None:
    path = tmp_path / "deny.txt"
    path.write_text("a buy\n  ! A buy back \n", encoding="utf-8")
    assert load_denylist(path) == ["a buy", "!a buy back"]
