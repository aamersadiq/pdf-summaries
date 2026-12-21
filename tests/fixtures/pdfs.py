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
