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
