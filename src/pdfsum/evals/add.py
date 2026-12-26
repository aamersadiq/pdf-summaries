"""`pdfsum eval add`: a PDF becomes a case of the test set."""

import re
import shutil
import tempfile
from pathlib import Path
from typing import cast

from pdfsum.evals.cases import (
    EVALS_DIR,
    KINDS,
    CasesError,
    EvalCase,
    Kind,
    load_manifest,
    save_manifest,
)
from pdfsum.pdf.tools import PdfUnreadable, page_count
from pdfsum.pipeline.files import place_new, sha256_file


def add_case(
    pdf: Path,
    kind: str,
    *,
    dataset_dir: Path,
    max_pages: int,
    evals_dir: Path = EVALS_DIR,
) -> EvalCase:
    """Copy ``pdf`` into the dataset folder as ``<case_id>.pdf`` and list it in the manifest.

    The copy is what gets checked, hashed and counted. The manifest is written last, so it
    never names a file that is not there.
    """
    if kind not in KINDS:
        raise CasesError(f"Unknown kind {kind!r}. Use one of: {', '.join(KINDS)}.")
    manifest = evals_dir / "manifest.yaml"
    loaded = manifest.read_bytes() if manifest.exists() else b""
    cases = load_manifest(manifest)
    dataset_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dataset_dir, prefix=".adding-") as folder:
        copy = Path(folder) / "case.pdf"
        shutil.copyfile(pdf, copy)
        pages = _pages(copy, pdf.name, max_pages)
        digest = sha256_file(copy)
        for case in cases:
            if case.sha256 == digest:
                raise CasesError(f"{pdf.name} has the same content as case {case.case_id}.")
        case_id = _next_case_id(kind, cases, evals_dir, dataset_dir)
        case = EvalCase(
            case_id=case_id,
            filename=f"{case_id}.pdf",
            sha256=digest,
            kind=cast(Kind, kind),
            pages=pages,
        )
        target = dataset_dir / case.filename
        try:
            place_new(copy, target)
        except FileExistsError as exc:
            raise CasesError(f"{target} has just appeared. Run the command again.") from exc
    try:
        if manifest.read_bytes() != loaded:
            raise CasesError(f"{manifest} was changed meanwhile. Run the command again.")
        save_manifest(manifest, [*cases, case])
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return case


def _pages(path: Path, name: str, max_pages: int) -> int:
    try:
        pages = page_count(path)
    except PdfUnreadable as exc:
        raise CasesError(f"{name} is not a readable PDF ({exc.reason}).") from exc
    if pages > max_pages:
        raise CasesError(
            f"{name} has {pages} pages; the app processes at most MAX_PAGES={max_pages}."
        )
    return pages


def _next_case_id(kind: str, cases: list[EvalCase], evals_dir: Path, dataset_dir: Path) -> str:
    """``<kind>-<NNN>``, after every number in use.

    A case removed from the manifest may have left files behind: its number is not reused,
    or an old answer key would be taken for the new PDF's.
    """
    pattern = re.compile(rf"{re.escape(kind)}-(\d+)(\.pdf)?")
    names = [case.case_id for case in cases]
    for folder in (evals_dir / "cases", dataset_dir):
        if folder.is_dir():
            names += [path.name for path in folder.iterdir()]
    numbers = [int(match.group(1)) for name in names if (match := pattern.fullmatch(name))]
    return f"{kind}-{max(numbers, default=0) + 1:03d}"
