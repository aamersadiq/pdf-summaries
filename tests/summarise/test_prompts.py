from pathlib import Path

import pytest

from pdfsum.config import Settings
from pdfsum.summarise.prompts import load_prompt

ROOT = Path(__file__).parent.parent.parent


def test_load_prompt_missing_version_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_prompt("summarise", "v999", tmp_path)


def test_load_prompt_reads_named_file(tmp_path: Path) -> None:
    (tmp_path / "summarise_v7.md").write_text("hello {page_count}", encoding="utf-8")
    assert load_prompt("summarise", "v7", tmp_path) == "hello {page_count}"


def test_default_settings_name_prompt_files_that_exist() -> None:
    s = Settings(_env_file=None)
    for name in ("summarise", "section", "combine"):
        text = load_prompt(name, s.prompt_version, ROOT / s.prompts_dir)
        assert text.strip(), name


def test_default_draft_prompt_is_v2_and_exists() -> None:
    s = Settings(_env_file=None)
    assert s.draft_prompt_version == "v2"
    assert load_prompt("draft_facts", s.draft_prompt_version, ROOT / s.prompts_dir).strip()
    assert (s.prompt_version, s.judge_prompt_version) == ("v1", "v1")


def test_draft_prompt_v2_asks_for_small_facts() -> None:
    text = load_prompt("draft_facts", "v2", ROOT / "prompts")
    for phrase in (
        "One main point per fact",
        "three at most",
        "must not contain a number that is not in `figures`",
        "Most important first",
        "max_must_include",
        "invented",
        "A period label such as `FY26` is not a figure",
    ):
        assert phrase in text, phrase


def test_summarise_prompt_has_placeholders_and_rules() -> None:
    text = load_prompt("summarise", "v1", ROOT / "prompts")
    assert "{page_count}" in text
    assert "{long_doc}" in text
    for phrase in ("only what the document says", "page", "opinion", "unreadable"):
        assert phrase in text.lower(), phrase


def test_all_prompts_are_lf() -> None:
    for path in (ROOT / "prompts").glob("*.md"):
        assert b"\r" not in path.read_bytes(), path.name
