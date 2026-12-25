"""Repository hygiene: tracked text files use LF line endings."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


@pytest.mark.skipif(
    shutil.which("git") is None or not (ROOT / ".git").exists(),
    reason="needs a git checkout",
)
def test_no_tracked_text_file_has_crlf_line_endings() -> None:
    """A committed CRLF file shows as fully rewritten in diffs and hides the real change."""
    # The `i/` column is the line-ending type of the committed (index) copy. Working copies
    # may be CRLF on a Windows checkout with autocrlf; that is not what gets committed.
    listing = subprocess.run(
        ["git", "ls-files", "--eol"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    offenders = []
    for line in listing.splitlines():
        info, name = line.split("\t", 1)
        if info.split()[0] in ("i/crlf", "i/mixed"):
            offenders.append(name)
    assert offenders == [], f"CRLF line endings in: {offenders}"


def test_gitattributes_forces_lf() -> None:
    path = ROOT / ".gitattributes"
    if not (ROOT / ".git").exists():
        pytest.skip("needs a git checkout")
    assert "* text=auto eol=lf" in path.read_text(encoding="utf-8").splitlines()


STRAYS = (
    "evals/report.pdf",
    "evals/cases/results-001/source.PDF",
    "evals/.writing-ab12.tmp",
    "evals/cases/results-001/.writing-cd34.tmp",
    "evals/reports/v1-claude-sonnet-5-5-20261225-1200.md",
)


@pytest.mark.skipif(
    shutil.which("git") is None or not (ROOT / ".git").exists(),
    reason="needs a git checkout",
)
def test_stray_files_under_evals_cannot_be_committed() -> None:
    """The test-set PDFs are never committed, wherever under evals/ they are put."""
    for name in STRAYS:
        done = subprocess.run(["git", "check-ignore", "-q", name], cwd=ROOT, check=False)
        assert done.returncode == 0, name
    for name in ("evals/cases/results-001/facts.yaml", "evals/reports/.gitkeep"):
        kept = subprocess.run(["git", "check-ignore", "-q", name], cwd=ROOT, check=False)
        assert kept.returncode == 1, name


def test_the_reports_folder_comes_with_the_clone() -> None:
    """Docker would make a missing one as root, and the eval service could not write to it."""
    if not (ROOT / ".git").exists():
        pytest.skip("needs a git checkout")
    assert (ROOT / "evals/reports/.gitkeep").is_file()


def test_stray_files_under_evals_are_not_copied_into_an_image() -> None:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "evals/**/*.[pP][dD][fF]" in lines
    assert "evals/**/.writing-*" in lines
    assert "evals/reports" in lines
