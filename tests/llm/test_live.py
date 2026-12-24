"""One real call per provider. Opt-in: `pytest -m live`. The Claude one costs money."""

from pathlib import Path

import pytest
from tests.fixtures.pdfs import make_text_pdf

from pdfsum.config import Settings
from pdfsum.llm.base import PdfInput
from pdfsum.llm.factory import make_llm_client
from pdfsum.summarise.schema import Summary

pytestmark = pytest.mark.live

PROMPT = (
    "Summarise this ASX announcement as JSON. Use only facts in the document. "
    "key_figures need page numbers. Leave sections empty."
)


def _run(provider: str, tmp_path: Path) -> None:
    pdf = make_text_pdf(
        tmp_path / "x.pdf",
        [
            "XYZ Ltd announces a placement\nXYZ has raised A$25 million at A$0.42 per share.",
            "The funds will be used for drilling at the Alpha project.",
        ],
    )
    settings = Settings(llm_provider=provider)
    client, model = make_llm_client(settings, "summary")
    result = client.generate(
        kind="single", prompt=PROMPT, schema=Summary, model=model, pdf=PdfInput(pdf, 1, 2)
    )
    assert isinstance(result.parsed, Summary)
    assert result.parsed.headline


def test_ollama_live(tmp_path: Path) -> None:
    _run("ollama", tmp_path)


def test_anthropic_live(tmp_path: Path) -> None:
    _run("anthropic", tmp_path)
