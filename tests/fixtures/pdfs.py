"""Builders for test PDFs."""

import os
from pathlib import Path

from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas


def make_text_pdf(path: Path, pages: list[str]) -> Path:
    c = canvas.Canvas(str(path), pagesize=A4)
    for text in pages:
        y = 800
        for line in text.splitlines() or [""]:
            c.drawString(50, y, line)
            y -= 16
        c.showPage()
    c.save()
    return path


def make_scanned_pdf(path: Path, pages: int) -> Path:
    images = [Image.new("RGB", (595, 842), "white") for _ in range(pages)]
    images[0].save(path, "PDF", save_all=True, append_images=images[1:])
    return path


def make_encrypted_pdf(path: Path) -> Path:
    source = path.with_name(path.stem + "_plain.pdf")
    make_text_pdf(source, ["secret"])
    writer = PdfWriter()
    for page in PdfReader(str(source)).pages:
        writer.add_page(page)
    writer.encrypt("password")
    with path.open("wb") as f:
        writer.write(f)
    source.unlink()
    return path


def make_corrupt_pdf(path: Path) -> Path:
    path.write_bytes(os.urandom(512))
    return path


def make_owner_only_encrypted_pdf(path: Path, algorithm: str | None = None) -> Path:
    """Encrypted with an empty user password: opens anywhere, restricted by an owner password.

    `algorithm` is passed to pypdf (default RC4-128; real ASX files use AES).
    """
    source = path.with_name(path.stem + "_plain.pdf")
    make_text_pdf(source, ["restricted"])
    writer = PdfWriter()
    for page in PdfReader(str(source)).pages:
        writer.add_page(page)
    if algorithm is None:
        writer.encrypt("", owner_password="owner")
    else:
        writer.encrypt("", owner_password="owner", algorithm=algorithm)
    with path.open("wb") as f:
        writer.write(f)
    source.unlink()
    return path


def make_owner_only_aes_pdf(path: Path) -> Path:
    """Owner-only AES-256 PDF, like the real ASX announcements."""
    return make_owner_only_encrypted_pdf(path, algorithm="AES-256")


def make_truncated_pdf(path: Path, pages: int = 3) -> Path:
    """A valid PDF cut in half, like a file that is only partly copied."""
    full = make_text_pdf(
        path.with_name(path.stem + "_full.pdf"), [f"page {i}" for i in range(pages)]
    )
    data = full.read_bytes()
    full.unlink()
    path.write_bytes(data[: len(data) // 2])
    return path


def make_zero_byte_pdf(path: Path) -> Path:
    path.write_bytes(b"")
    return path


def make_zero_page_pdf(path: Path) -> Path:
    writer = PdfWriter()
    with path.open("wb") as f:
        writer.write(f)
    return path
