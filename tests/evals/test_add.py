"""`eval add`: a PDF becomes a case of the test set."""

import hashlib
from pathlib import Path
from typing import Any

import pytest
from tests.fixtures.pdfs import make_corrupt_pdf, make_encrypted_pdf, make_text_pdf

from pdfsum.evals import add as add_module
from pdfsum.evals.add import add_case
from pdfsum.evals.cases import CasesError, load_manifest, save_manifest


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    """The source folder, the evals folder and the dataset folder."""
    source, evals, dataset = (tmp_path / name for name in ("source", "evals", "dataset"))
    for folder in (source, evals, dataset):
        folder.mkdir()
    save_manifest(evals / "manifest.yaml", [])
    return source, evals, dataset


def _stored(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def test_add_copies_the_pdf_and_records_it(paths: tuple[Path, Path, Path]) -> None:
    source, evals, dataset = paths
    first = make_text_pdf(source / "My Results 02791234.pdf", ["one", "two"])
    second = make_text_pdf(source / "other.pdf", ["three"])

    case = add_case(first, "results", evals_dir=evals, dataset_dir=dataset, max_pages=10)
    other = add_case(second, "results", evals_dir=evals, dataset_dir=dataset, max_pages=10)

    assert (case.case_id, case.filename, case.pages) == ("results-001", "results-001.pdf", 2)
    assert case.sha256 == hashlib.sha256(first.read_bytes()).hexdigest()
    assert other.case_id == "results-002"
    assert load_manifest(evals / "manifest.yaml") == [case, other]
    assert _stored(dataset) == ["results-001.pdf", "results-002.pdf"]
    assert first.exists()


def test_a_removed_case_number_with_old_files_is_not_reused(
    paths: tuple[Path, Path, Path],
) -> None:
    source, evals, dataset = paths
    (evals / "cases" / "results-001").mkdir(parents=True)  # its old facts
    (dataset / "results-002.pdf").write_bytes(b"old")
    pdf = make_text_pdf(source / "a.pdf", ["x"])
    case = add_case(pdf, "results", evals_dir=evals, dataset_dir=dataset, max_pages=10)
    assert case.case_id == "results-003"
    assert (dataset / "results-002.pdf").read_bytes() == b"old"


def test_add_refuses_with_a_plain_reason(paths: tuple[Path, Path, Path]) -> None:
    source, evals, dataset = paths
    good = make_text_pdf(source / "good.pdf", ["one"])
    add_case(good, "results", evals_dir=evals, dataset_dir=dataset, max_pages=2)
    bad = {
        "corrupt": make_corrupt_pdf(source / "corrupt.pdf"),
        "encrypted": make_encrypted_pdf(source / "locked.pdf"),
        "MAX_PAGES": make_text_pdf(source / "long.pdf", ["1", "2", "3"]),
        "results-001": good,
    }
    for reason, pdf in bad.items():
        with pytest.raises(CasesError, match=reason):
            add_case(pdf, "scanned", evals_dir=evals, dataset_dir=dataset, max_pages=2)
    with pytest.raises(CasesError, match="gossip"):
        add_case(good, "gossip", evals_dir=evals, dataset_dir=dataset, max_pages=2)
    assert _stored(dataset) == ["results-001.pdf"]
    assert len(load_manifest(evals / "manifest.yaml")) == 1


def test_a_failed_manifest_write_leaves_nothing_behind(
    paths: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, evals, dataset = paths

    def boom(*args: object) -> None:
        raise OSError("read only")

    monkeypatch.setattr(add_module, "save_manifest", boom)
    pdf = make_text_pdf(source / "a.pdf", ["x"])
    with pytest.raises(OSError):
        add_case(pdf, "results", evals_dir=evals, dataset_dir=dataset, max_pages=10)
    assert _stored(dataset) == []
    assert load_manifest(evals / "manifest.yaml") == []


def test_add_never_overwrites_a_pdf_that_appears_meanwhile(
    paths: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, evals, dataset = paths
    next_id = add_module._next_case_id

    def taken(*args: Any) -> str:
        case_id = next_id(*args)
        (dataset / f"{case_id}.pdf").write_bytes(b"theirs")
        return case_id

    monkeypatch.setattr(add_module, "_next_case_id", taken)
    pdf = make_text_pdf(source / "a.pdf", ["x"])
    with pytest.raises(CasesError, match="results-001.pdf"):
        add_case(pdf, "results", evals_dir=evals, dataset_dir=dataset, max_pages=10)
    assert (dataset / "results-001.pdf").read_bytes() == b"theirs"


def test_add_never_overwrites_a_manifest_edited_meanwhile(
    paths: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, evals, dataset = paths
    manifest = evals / "manifest.yaml"
    pages = add_module._pages

    def edited(*args: Any) -> int:
        manifest.write_text("# edited\n[]\n", encoding="utf-8")
        return pages(*args)

    monkeypatch.setattr(add_module, "_pages", edited)
    pdf = make_text_pdf(source / "a.pdf", ["x"])
    with pytest.raises(CasesError, match="manifest.yaml"):
        add_case(pdf, "results", evals_dir=evals, dataset_dir=dataset, max_pages=10)
    assert manifest.read_text(encoding="utf-8") == "# edited\n[]\n"
    assert _stored(dataset) == []
