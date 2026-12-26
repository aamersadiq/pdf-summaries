"""The offline test set's files: the manifest and each case's answer key.

- ``evals/manifest.yaml`` lists the cases. Their PDFs live outside git, in ``EVAL_DATASET_DIR``.
- ``evals/cases/<case_id>/facts.yaml`` says what a case's summary must and must not say.

Both are edited by people, so every problem is a ``CasesError`` that names the file and says
what is wrong. Saving never leaves a half-written file.
"""

import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Annotated, Any, Literal, get_args

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, field_validator

from pdfsum.pipeline.files import place_new, sha256_file

EVALS_DIR = Path("evals")
DATASET = "asx-summaries-eval"
"""The test set's name in Langfuse."""

SHORT_DOC_MAX_FACTS = 8
LONG_DOC_MAX_FACTS = 20

Kind = Literal[
    "results",
    "quarterly",
    "capital-raising",
    "exploration",
    "annual-report",
    "presentation",
    "director-change",
    "trading-halt",
    "short-notice",
    "scanned",
    "tricky",
]
"""The kinds of the test set (TRACING_AND_EVALUATIONS.md §3.4)."""

KINDS: tuple[str, ...] = get_args(Kind)

# A case_id names a folder and a file, so it can hold nothing that leads elsewhere.
_CASE_ID = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_MANIFEST_HEADER = "# The offline test set. `pdfsum eval add` writes this file.\n"


class CasesError(Exception):
    """A test-set file, or a request to change it, is not usable. The message says why."""


class FactItem(BaseModel):
    """One fact the summary must include, with the figures it must give."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    fact: str = Field(min_length=1)
    figures: list[str]


class Facts(BaseModel):
    """The answer key of one case (``facts.yaml``)."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    reviewed: bool
    """True once a person has checked the model's draft."""
    must_include: list[FactItem] = Field(min_length=1)
    must_not_include: list[str]
    """Known traps, in plain words."""

    @field_validator("must_include")
    @classmethod
    def _unique_ids(cls, value: list[FactItem]) -> list[FactItem]:
        repeated = [i for i, n in Counter(item.id for item in value).items() if n > 1]
        if repeated:
            raise ValueError(f"fact ids are used more than once: {', '.join(repeated)}")
        return value


def _lower(value: Any) -> Any:
    """A hash is the same in capitals. Kept in one form, so equal hashes are found."""
    return value.lower() if isinstance(value, str) else value


class EvalCase(BaseModel):
    """One line of the manifest."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    filename: str
    """The PDF's name in the dataset folder (a name, never a path)."""
    sha256: Annotated[str, BeforeValidator(_lower), Field(pattern=r"^[0-9a-f]{64}$")]
    kind: Kind
    pages: int = Field(ge=1)

    @field_validator("case_id")
    @classmethod
    def _safe_case_id(cls, value: str) -> str:
        if not _CASE_ID.fullmatch(value):
            raise ValueError("a case_id holds only lower-case letters, digits and single hyphens")
        return value

    @field_validator("filename")
    @classmethod
    def _plain_name(cls, value: str) -> str:
        if value in ("", ".", "..") or any(c in value for c in "/\\:\0"):
            raise ValueError("a filename is a name in the dataset folder, not a path")
        return value


def item_id(case_id: str) -> str:
    """The case's item in the Langfuse dataset. Ids are unique per project, hence the prefix."""
    return f"{DATASET}-{case_id}"


def facts_sha256(facts: Facts) -> str:
    """Names the content of an answer key. Comments, layout and ``reviewed`` do not count."""
    content = facts.model_dump(exclude={"reviewed"})
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def facts_path(case_id: str, evals_dir: Path = EVALS_DIR) -> Path:
    if not _CASE_ID.fullmatch(case_id):
        raise CasesError(f"{case_id!r} is not a valid case_id.")
    return evals_dir / "cases" / case_id / "facts.yaml"


def max_facts(pages: int, long_doc_pages: int) -> int:
    return SHORT_DOC_MAX_FACTS if pages <= long_doc_pages else LONG_DOC_MAX_FACTS


def check_fact_limit(facts: Facts, pages: int, *, long_doc_pages: int) -> None:
    limit = max_facts(pages, long_doc_pages)
    count = len(facts.must_include)
    if count > limit:
        raise ValueError(
            f"must_include has {count} facts; a document of {pages} pages may have at most {limit}."
        )


def _read_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CasesError(f"{path} does not exist. Run this from the project folder.") from None
    except OSError as exc:
        raise CasesError(f"{path} cannot be read: {exc}") from exc
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise CasesError(f"{path} is not valid YAML: {exc}") from exc


def _problems(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'the file'}: {error['msg']}"
        for error in exc.errors()
    )


def load_manifest(path: Path) -> list[EvalCase]:
    """The cases. A missing or empty file is an error: it must not read as "no cases"."""
    data = _read_yaml(path)
    if not isinstance(data, list):
        raise CasesError(f"{path} must hold a list of cases ([] when there are none).")
    cases = []
    for number, entry in enumerate(data, start=1):
        try:
            cases.append(EvalCase.model_validate(entry))
        except ValidationError as exc:
            raise CasesError(f"{path}, case {number}: {_problems(exc)}") from exc
    for label, values in (
        ("case_id", [case.case_id for case in cases]),
        ("filename", [case.filename for case in cases]),
    ):
        repeated = [value for value, n in Counter(values).items() if n > 1]
        if repeated:
            raise CasesError(f"{path}: {label} used more than once: {', '.join(repeated)}")
    same_pdf: dict[str, list[str]] = {}
    for case in cases:
        same_pdf.setdefault(case.sha256, []).append(case.case_id)
    copies = "; ".join(", ".join(ids) for ids in same_pdf.values() if len(ids) > 1)
    if copies:
        # Counted more than once, one PDF would pass for the many the gate asks for.
        raise CasesError(f"{path}: the same PDF (sha256) is listed for these cases: {copies}")
    return cases


def save_manifest(path: Path, cases: Sequence[EvalCase]) -> None:
    write_atomic(
        path, _MANIFEST_HEADER + _dump([case.model_dump() for case in cases]), overwrite=True
    )


def load_facts(case: EvalCase, evals_dir: Path = EVALS_DIR, *, long_doc_pages: int) -> Facts | None:
    """The case's answer key, checked. None if it has none yet."""
    path = facts_path(case.case_id, evals_dir)
    if not path.exists():
        return None
    try:
        facts = Facts.model_validate(_read_yaml(path))
    except ValidationError as exc:
        hint = " (put quotes around figures)" if "figures" in str(exc) else ""
        raise CasesError(f"{path}: {_problems(exc)}{hint}") from exc
    if facts.case_id != case.case_id:
        raise CasesError(f"{path}: case_id is {facts.case_id!r}, not {case.case_id!r}.")
    try:
        check_fact_limit(facts, case.pages, long_doc_pages=long_doc_pages)
    except ValueError as exc:
        raise CasesError(f"{path}: {exc}") from exc
    return facts


def save_facts(facts: Facts, evals_dir: Path = EVALS_DIR, *, header: Sequence[str] = ()) -> Path:
    """Write a new ``facts.yaml`` with ``header`` as comment lines. Never overwrites one.

    A person owns the file once it exists, so ``FileExistsError`` is raised for it.
    """
    path = facts_path(facts.case_id, evals_dir)
    if path.exists():
        raise FileExistsError(f"{path} already exists.")
    # One line each: a line break inside a comment would end the comment.
    comments = "".join(f"# {' '.join(line.split())}\n" for line in header)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, comments + _dump(facts.model_dump()), overwrite=False)
    return path


def verify_dataset(cases: Sequence[EvalCase], dataset_dir: Path) -> list[str]:
    """What is wrong with the cases' PDFs: missing files and changed content."""
    problems = []
    for case in cases:
        path = dataset_dir / case.filename
        if not path.is_file():
            problems.append(f"{case.case_id}: missing file {path}")
        elif sha256_file(path) != case.sha256:
            problems.append(
                f"{case.case_id}: {path} has changed (its SHA-256 is not the manifest's)"
            )
    return problems


class _NoAliases(yaml.SafeDumper):
    """People edit these files: never write ``&id001`` / ``*id001``."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def _dump(data: Any) -> str:
    return yaml.dump(data, Dumper=_NoAliases, sort_keys=False, allow_unicode=True, width=100)


def write_atomic(path: Path, text: str, *, overwrite: bool) -> None:
    """Write beside the target, then put it in place: the target is always whole.

    Without ``overwrite``, raises ``FileExistsError`` if the target is there by then.
    """
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".writing-", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        with suppress(OSError):  # some bind mounts and shares cannot change modes
            temporary.chmod(0o644)  # mkstemp makes it 0600
        if overwrite:
            os.replace(temporary, path)
        else:
            place_new(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
