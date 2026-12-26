import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

import pypdfium2
import pytest
from PIL import Image
from pypdf import PageObject, PdfReader
from pypdf.errors import DependencyError
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from tests.fixtures.pdfs import (
    make_corrupt_pdf,
    make_encrypted_pdf,
    make_owner_only_aes_pdf,
    make_owner_only_encrypted_pdf,
    make_scanned_pdf,
    make_text_pdf,
    make_truncated_pdf,
    make_zero_byte_pdf,
    make_zero_page_pdf,
)

from pdfsum.pdf import tools
from pdfsum.pdf.tools import (
    PdfUnreadable,
    extract_pages,
    has_text_layer,
    page_count,
    page_texts,
    render_pages_png,
    split_ranges,
)

LONG_TEXT = "Revenue rose strongly during the half year to December."


def _text_pdf(tmp_path: Path, n: int = 3) -> Path:
    return make_text_pdf(tmp_path / "t.pdf", [f"{LONG_TEXT} page {i + 1}" for i in range(n)])


def test_page_count_text_pdf(tmp_path: Path) -> None:
    assert page_count(_text_pdf(tmp_path, 3)) == 3


def test_encrypted_raises_unreadable_encrypted(tmp_path: Path) -> None:
    with pytest.raises(PdfUnreadable) as exc:
        page_count(make_encrypted_pdf(tmp_path / "e.pdf"))
    assert exc.value.reason == "encrypted"


_OWNER_ONLY = [
    pytest.param(make_owner_only_encrypted_pdf, id="rc4"),
    pytest.param(make_owner_only_aes_pdf, id="aes256"),
]


@pytest.mark.parametrize("build", _OWNER_ONLY)
def test_owner_only_pdf_is_readable(tmp_path: Path, build: Callable[[Path], Path]) -> None:
    path = build(tmp_path / "o.pdf")
    assert PdfReader(str(path)).is_encrypted
    assert page_count(path) == 1
    assert "restricted" in page_texts(path)[0]


@pytest.mark.parametrize("build", _OWNER_ONLY)
def test_owner_only_extract_pages_is_not_encrypted(
    tmp_path: Path, build: Callable[[Path], Path]
) -> None:
    path = build(tmp_path / "o.pdf")
    out = extract_pages(path, 1, 1)  # full range: must still be rebuilt, never raw bytes
    reader = PdfReader(BytesIO(out))
    assert reader.is_encrypted is False
    assert "restricted" in (reader.pages[0].extract_text() or "")


@pytest.mark.parametrize("build", _OWNER_ONLY)
def test_owner_only_render_returns_png(tmp_path: Path, build: Callable[[Path], Path]) -> None:
    images = render_pages_png(build(tmp_path / "o.pdf"), 1, 1)
    assert len(images) == 1
    assert images[0].startswith(b"\x89PNG")


def test_missing_cryptography_is_reported_as_encrypted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_crypto(*args: object, **kwargs: object) -> None:
        raise DependencyError("cryptography>=3.1 is required for AES algorithm")

    monkeypatch.setattr(tools, "PdfReader", no_crypto)
    with pytest.raises(PdfUnreadable) as exc:
        page_count(_text_pdf(tmp_path))
    assert exc.value.reason == "encrypted"
    assert "cryptography" in str(exc.value)


def test_corrupt_raises_unreadable_corrupt(tmp_path: Path) -> None:
    with pytest.raises(PdfUnreadable) as exc:
        page_count(make_corrupt_pdf(tmp_path / "c.pdf"))
    assert exc.value.reason == "corrupt"


def test_truncated_pdf_is_corrupt(tmp_path: Path) -> None:
    with pytest.raises(PdfUnreadable) as exc:
        page_count(make_truncated_pdf(tmp_path / "half.pdf"))
    assert exc.value.reason == "corrupt"


def test_zero_byte_file_is_corrupt(tmp_path: Path) -> None:
    with pytest.raises(PdfUnreadable) as exc:
        page_count(make_zero_byte_pdf(tmp_path / "z.pdf"))
    assert exc.value.reason == "corrupt"


def test_missing_file_propagates_oserror(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        page_count(tmp_path / "nope.pdf")


def test_permission_error_propagates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _text_pdf(tmp_path)

    def locked(*args: object, **kwargs: object) -> None:
        raise PermissionError("file is held open by another process")

    monkeypatch.setattr("pdfsum.pdf.tools.PdfReader", locked)
    with pytest.raises(PermissionError):
        page_count(src)


def test_programming_error_is_not_corrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _text_pdf(tmp_path)

    def buggy(*args: object, **kwargs: object) -> None:
        raise TypeError("our bug")

    monkeypatch.setattr("pdfsum.pdf.tools.PdfReader", buggy)
    with pytest.raises(TypeError):
        page_count(src)


def test_zero_page_pdf_is_no_pages(tmp_path: Path) -> None:
    with pytest.raises(PdfUnreadable) as exc:
        page_count(make_zero_page_pdf(tmp_path / "np.pdf"))
    assert exc.value.reason == "no_pages"


def test_page_texts_one_per_page(tmp_path: Path) -> None:
    texts = page_texts(_text_pdf(tmp_path, 2))
    assert len(texts) == 2
    assert "Revenue rose" in texts[0]
    assert "page 2" in texts[1]


def test_page_texts_expands_joined_letters_in_a_real_pdf(tmp_path: Path) -> None:
    # Bitstream Vera comes with reportlab and has the joined letters; the built-in fonts do not.
    pdfmetrics.registerFont(TTFont("Vera", "Vera.ttf"))
    path = tmp_path / "t.pdf"
    page = canvas.Canvas(str(path))
    page.setFont("Vera", 12)
    page.drawString(50, 800, "\ufb01rst \ufb01ve \ufb02oats 10\u00b2 \u00bd")
    page.save()
    assert "\ufb01" in PdfReader(str(path)).pages[0].extract_text()  # the fault is in the PDF
    assert page_texts(path)[0].strip() == "first five floats 10\u00b2 \u00bd"


def test_page_texts_expands_the_seven_joined_letters_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    others = "10\u00b2 \u00bd \u2460 \uff11 \u2122 \ufb13"
    raw = "\ufb00 \ufb01 \ufb02 \ufb03 \ufb04 \ufb05 \ufb06 " + others
    monkeypatch.setattr(PageObject, "extract_text", lambda self: raw)
    assert page_texts(_text_pdf(tmp_path, 1)) == ["ff fi fl ffi ffl st st " + others]


def test_page_texts_unreadable_raises(tmp_path: Path) -> None:
    with pytest.raises(PdfUnreadable):
        page_texts(make_corrupt_pdf(tmp_path / "c.pdf"))


def test_scanned_has_no_text_layer(tmp_path: Path) -> None:
    texts = page_texts(make_scanned_pdf(tmp_path / "s.pdf", 3))
    assert texts == ["", "", ""]
    assert has_text_layer(texts) is False


def test_text_pdf_has_text_layer(tmp_path: Path) -> None:
    assert has_text_layer(page_texts(_text_pdf(tmp_path))) is True


def test_has_text_layer_half_threshold() -> None:
    good = "x" * 20
    assert has_text_layer([good, ""]) is True
    assert has_text_layer([good, "", ""]) is False
    assert has_text_layer([" " * 30, "x" * 19]) is False
    assert has_text_layer([]) is False


def test_split_ranges() -> None:
    assert split_ranges(95, 40) == [(1, 40), (41, 80), (81, 95)]
    assert split_ranges(40, 40) == [(1, 40)]
    assert split_ranges(1, 40) == [(1, 1)]
    assert split_ranges(41, 40) == [(1, 40), (41, 41)]


@pytest.mark.parametrize(("n", "s"), [(0, 40), (-1, 40), (10, 0), (10, -5)])
def test_split_ranges_rejects_bad_input(n: int, s: int) -> None:
    with pytest.raises(ValueError, match="must be at least 1"):
        split_ranges(n, s)


def test_extract_pages_count(tmp_path: Path) -> None:
    src = _text_pdf(tmp_path, 5)
    data = extract_pages(src, 2, 4)
    out = tmp_path / "out.pdf"
    out.write_bytes(data)
    reader = PdfReader(str(out))
    assert len(reader.pages) == 3
    assert "page 2" in (reader.pages[0].extract_text() or "")
    assert "page 4" in (reader.pages[2].extract_text() or "")


@pytest.mark.parametrize(("first", "last"), [(0, 2), (3, 2), (1, 4), (-1, 1)])
def test_extract_pages_rejects_bad_range(tmp_path: Path, first: int, last: int) -> None:
    with pytest.raises(ValueError, match="page range"):
        extract_pages(_text_pdf(tmp_path, 3), first, last)


def test_render_returns_png_bytes(tmp_path: Path) -> None:
    images = render_pages_png(_text_pdf(tmp_path, 3), 2, 3)
    assert len(images) == 2
    assert all(img.startswith(b"\x89PNG") for img in images)


def test_render_scale_changes_size(tmp_path: Path) -> None:
    src = _text_pdf(tmp_path, 1)
    small = render_pages_png(src, 1, 1, scale=1.0)[0]
    big = render_pages_png(src, 1, 1, scale=2.0)[0]
    assert len(big) > len(small)


@pytest.mark.parametrize(("first", "last"), [(0, 1), (2, 1), (1, 4)])
def test_render_rejects_bad_range(tmp_path: Path, first: int, last: int) -> None:
    with pytest.raises(ValueError, match="page range"):
        render_pages_png(_text_pdf(tmp_path, 3), first, last)


def test_render_unreadable_raises(tmp_path: Path) -> None:
    with pytest.raises(PdfUnreadable):
        render_pages_png(make_truncated_pdf(tmp_path / "h.pdf"), 1, 1)


def test_only_one_thread_renders_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PDFium is not thread-safe: two threads in it at once crash the process or spoil an image.
    Sections of a long PDF are rendered in several threads (``OLLAMA_MAX_CONCURRENCY``)."""
    pdf = _text_pdf(tmp_path, 1)
    guard = threading.Lock()
    inside: list[int] = []
    most: list[int] = []
    closed: list[bool] = []

    class Bitmap:
        def to_pil(self) -> Image.Image:
            return Image.new("RGB", (1, 1))

        def close(self) -> None:  # this calls PDFium too
            closed.append(tools._PDFIUM.locked())

    class Page:
        def render(self, scale: float) -> Bitmap:
            time.sleep(0.05)
            return Bitmap()

        def close(self) -> None: ...

    class Document:  # not PDFium itself: it could crash the test run
        def __init__(self, _path: str) -> None:
            with guard:
                inside.append(1)
                most.append(len(inside))

        def __getitem__(self, _index: int) -> Page:
            return Page()

        def close(self) -> None:
            with guard:
                inside.pop()

    monkeypatch.setattr(pypdfium2, "PdfDocument", Document)
    with ThreadPoolExecutor(4) as pool:
        images = list(pool.map(lambda _: render_pages_png(pdf, 1, 1), range(4)))
    assert [len(made) for made in images] == [1] * 4
    assert max(most) == 1
    assert closed == [True] * 4
