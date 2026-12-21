from pathlib import Path

import pytest
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from tests.fixtures.pdfs import (
    make_corrupt_pdf,
    make_encrypted_pdf,
    make_scanned_pdf,
    make_text_pdf,
)


def test_text_pdf_has_text_per_page(tmp_path: Path) -> None:
    p = make_text_pdf(tmp_path / "t.pdf", ["alpha", "beta"])
    pages = PdfReader(str(p)).pages
    assert [pg.extract_text().strip() for pg in pages] == ["alpha", "beta"]


def test_scanned_pdf_has_no_text(tmp_path: Path) -> None:
    p = make_scanned_pdf(tmp_path / "s.pdf", 3)
    pages = PdfReader(str(p)).pages
    assert len(pages) == 3
    assert all(pg.extract_text().strip() == "" for pg in pages)


def test_encrypted_pdf_is_encrypted(tmp_path: Path) -> None:
    assert PdfReader(str(make_encrypted_pdf(tmp_path / "e.pdf"))).is_encrypted


def test_corrupt_pdf_does_not_open(tmp_path: Path) -> None:
    with pytest.raises(PdfReadError):
        PdfReader(str(make_corrupt_pdf(tmp_path / "c.pdf")))
