"""PDF helpers: page count, text per page, splitting, extracting and rendering pages.

Every function that opens a file raises `PdfUnreadable` for a bad file, never a
raw library error. Page numbers are 1-based and ranges are inclusive.
"""

import io
import struct
import threading
import zlib
from pathlib import Path
from typing import Literal

import pypdfium2
from pypdf import PasswordType, PdfReader, PdfWriter
from pypdf.errors import DependencyError, PyPdfError

UnreadableReason = Literal["encrypted", "corrupt", "no_pages"]

MIN_TEXT_CHARS_PER_PAGE = 20

# PDFium is not thread-safe: two threads in it at once can crash the process or spoil an image.
_PDFIUM = threading.Lock()

# Joined letters that some PDFs give as one character, so that "five" is not found. Only these
# seven: general Unicode folding (NFKC) would also turn "10\u00b2" into "102", a false number.
_JOINED_LETTERS = str.maketrans(
    {
        "\ufb00": "ff",
        "\ufb01": "fi",
        "\ufb02": "fl",
        "\ufb03": "ffi",
        "\ufb04": "ffl",
        "\ufb05": "st",
        "\ufb06": "st",
    }
)

# Errors that mean "this file is damaged". Deliberately narrow:
# - OSError (missing file, PermissionError while a copy still holds it) is NOT
#   here: it is not the PDF's fault, so it must propagate as transient.
# - Programming errors (TypeError, AttributeError) must propagate too.
# - PyPdfError: pypdf's own family (PdfReadError, PdfStreamError, EmptyFileError).
#   Our truncated, zero-byte and garbage fixtures all raise these.
# - The stdlib types below are known to leak from pypdf's parser and filters on
#   damaged input (not reproduced by our fixtures): ValueError and KeyError and
#   IndexError from bad xref/object tables, struct.error and zlib.error from
#   broken streams, RecursionError from reference loops.
_DAMAGED_PDF_ERRORS = (
    PyPdfError,
    ValueError,
    KeyError,
    IndexError,
    struct.error,
    zlib.error,
    RecursionError,
)


class PdfUnreadable(Exception):
    """The PDF cannot be processed. `reason` is `encrypted`, `corrupt` or `no_pages`."""

    def __init__(self, reason: UnreadableReason, detail: str = "") -> None:
        self.reason: UnreadableReason = reason
        message = f"PDF is unreadable: {reason}"
        super().__init__(f"{message} ({detail})" if detail else message)


def _open(path: Path) -> PdfReader:
    """Open a PDF and check it is usable: opens without a password, readable, has pages.

    A PDF encrypted only to restrict copying or printing (an owner password) opens
    with an empty password and is processed. A PDF that needs a password to open
    raises `PdfUnreadable("encrypted")`. Callers never send the raw file to a
    model: pages are re-written (`extract_pages`), rendered or read as text, so no
    encrypted bytes leave this module.
    """
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
            raise PdfUnreadable("encrypted")
        n_pages = len(reader.pages)
    except PdfUnreadable:
        raise
    except DependencyError as exc:
        # pypdf needs `cryptography` for AES; a missing package is not a damaged file.
        raise PdfUnreadable("encrypted", f"missing dependency: {exc}") from exc
    except _DAMAGED_PDF_ERRORS as exc:
        raise PdfUnreadable("corrupt", f"{type(exc).__name__}: {exc}") from exc
    if n_pages == 0:
        raise PdfUnreadable("no_pages")
    return reader


def _check_range(first: int, last: int, n_pages: int) -> None:
    if not 1 <= first <= last <= n_pages:
        raise ValueError(
            f"Invalid page range {first}-{last}: the PDF has {n_pages} pages "
            "and the range must satisfy 1 <= first <= last <= pages."
        )


def page_count(path: Path) -> int:
    """Number of pages. Raises `PdfUnreadable` for a bad file."""
    return len(_open(path).pages)


def page_texts(path: Path) -> list[str]:
    """Text of each page, in order, with joined letters written out ("\ufb01" as "fi").

    A scanned page gives an empty string.
    """
    reader = _open(path)
    try:
        return [(page.extract_text() or "").translate(_JOINED_LETTERS) for page in reader.pages]
    except _DAMAGED_PDF_ERRORS as exc:
        raise PdfUnreadable("corrupt", f"{type(exc).__name__}: {exc}") from exc


def has_text_layer(texts: list[str]) -> bool:
    """True when at least half the pages have 20 or more non-space characters."""
    if not texts:
        return False
    with_text = sum(1 for t in texts if len("".join(t.split())) >= MIN_TEXT_CHARS_PER_PAGE)
    return with_text * 2 >= len(texts)


def split_ranges(n_pages: int, section_pages: int) -> list[tuple[int, int]]:
    """Cut `n_pages` into consecutive 1-based inclusive ranges of `section_pages`."""
    if n_pages < 1:
        raise ValueError(f"n_pages must be at least 1, got {n_pages}.")
    if section_pages < 1:
        raise ValueError(f"section_pages must be at least 1, got {section_pages}.")
    return [
        (start, min(start + section_pages - 1, n_pages))
        for start in range(1, n_pages + 1, section_pages)
    ]


def extract_pages(path: Path, first: int, last: int) -> bytes:
    """A new PDF holding only pages `first` to `last`."""
    reader = _open(path)
    _check_range(first, last, len(reader.pages))
    writer = PdfWriter()
    try:
        for index in range(first - 1, last):
            writer.add_page(reader.pages[index])
        buffer = io.BytesIO()
        writer.write(buffer)
    except _DAMAGED_PDF_ERRORS as exc:
        raise PdfUnreadable("corrupt", f"{type(exc).__name__}: {exc}") from exc
    return buffer.getvalue()


def render_pages_png(path: Path, first: int, last: int, scale: float = 1.5) -> list[bytes]:
    """Render pages `first` to `last` as PNG images (pypdfium2). One thread at a time."""
    _check_range(first, last, page_count(path))
    with _PDFIUM:
        return _render(path, first, last, scale)


def _render(path: Path, first: int, last: int, scale: float) -> list[bytes]:
    images: list[bytes] = []
    try:
        document = pypdfium2.PdfDocument(str(path))
    except pypdfium2.PdfiumError as exc:
        raise PdfUnreadable("corrupt", f"{type(exc).__name__}: {exc}") from exc
    try:
        for index in range(first - 1, last):
            page = document[index]
            try:
                bitmap = page.render(scale=scale)
                try:
                    buffer = io.BytesIO()
                    bitmap.to_pil().save(buffer, format="PNG")
                    images.append(buffer.getvalue())
                finally:
                    bitmap.close()  # after the image is used: they can share memory
            finally:
                page.close()
    except pypdfium2.PdfiumError as exc:
        raise PdfUnreadable("corrupt", f"PdfiumError: {exc}") from exc
    finally:
        document.close()
    return images
