"""The facts of one eval case."""

import hashlib
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from pdfsum.evals import cases as cases_module
from pdfsum.evals.cases import (
    CasesError,
    EvalCase,
    Facts,
    check_fact_limit,
    load_facts,
    load_manifest,
    save_facts,
    save_manifest,
    verify_dataset,
)


def _data(**changes: Any) -> dict[str, Any]:
    return {
        "case_id": "cap-raise-003",
        "reviewed": False,
        "must_include": [{"id": "amount", "fact": "Raises $25.0 million", "figures": ["$25.0m"]}],
        "must_not_include": [],
        **changes,
    }


def test_facts_parse() -> None:
    facts = Facts.model_validate(_data())
    assert facts.must_include[0].figures == ["$25.0m"]


def test_facts_need_something_to_include() -> None:
    with pytest.raises(ValidationError):
        Facts.model_validate(_data(must_include=[]))


def test_fact_ids_are_unique() -> None:
    fact = {"id": "amount", "fact": "x", "figures": []}
    with pytest.raises(ValidationError, match="amount"):
        Facts.model_validate(_data(must_include=[fact, fact]))


ROOT = Path(__file__).resolve().parents[2]


def _case(case_id: str = "capital-raising-001", pages: int = 10, **changes: Any) -> EvalCase:
    data = {
        "case_id": case_id,
        "filename": f"{case_id}.pdf",
        "sha256": "0" * 64,
        "kind": "capital-raising",
        "pages": pages,
        **changes,
    }
    return EvalCase.model_validate(data)


def _facts(count: int = 1, case_id: str = "capital-raising-001", **changes: Any) -> Facts:
    items = [{"id": f"f{n}", "fact": f"Fact {n}", "figures": []} for n in range(count)]
    return Facts.model_validate(_data(case_id=case_id, must_include=items, **changes))


def _write_facts(evals_dir: Path, text: str, case_id: str = "capital-raising-001") -> Path:
    path = evals_dir / "cases" / case_id / "facts.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(("pages", "limit"), [(10, 8), (20, 8), (21, 20)])
def test_facts_limit_enforced(tmp_path: Path, pages: int, limit: int) -> None:
    case = _case(pages=pages)
    check_fact_limit(_facts(limit), pages, long_doc_pages=20)
    with pytest.raises(ValueError, match=f"at most {limit}"):
        check_fact_limit(_facts(limit + 1), pages, long_doc_pages=20)
    save_facts(_facts(limit + 1), tmp_path)  # a person added one too many
    with pytest.raises(CasesError, match=rf"facts\.yaml.*at most {limit}"):
        load_facts(case, tmp_path, long_doc_pages=20)


def test_missing_facts_load_as_none(tmp_path: Path) -> None:
    assert load_facts(_case(), tmp_path, long_doc_pages=20) is None


def test_saved_facts_are_easy_to_edit_and_load_again(tmp_path: Path) -> None:
    fact = {"id": "amount", "fact": "Raises A$25m at Peñón", "figures": ["$25m"]}
    facts = Facts.model_validate(_data(case_id="capital-raising-001", must_include=[fact]))
    path = save_facts(facts, tmp_path, header=["Check me.", "a\nb: c"])
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Check me.\n# a b: c\ncase_id: capital-raising-001\n")
    assert "Peñón" in text
    assert "&id" not in text and "*id" not in text
    keys = [line.split(":")[0] for line in text.splitlines() if line[0] not in "# -"]
    assert keys == ["case_id", "reviewed", "must_include", "must_not_include"]
    assert load_facts(_case(), tmp_path, long_doc_pages=20) == facts
    assert [p.name for p in path.parent.iterdir()] == ["facts.yaml"]


def test_save_facts_never_overwrites(tmp_path: Path) -> None:
    path = save_facts(_facts(1), tmp_path)
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        save_facts(_facts(2), tmp_path)
    assert path.read_bytes() == before


def test_save_facts_keeps_a_file_that_appears_while_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person saves their answer key between the check and the write."""
    path = tmp_path / "cases" / "capital-raising-001" / "facts.yaml"
    dump = cases_module._dump

    def meanwhile(data: Any) -> str:
        path.write_text("mine", encoding="utf-8")
        return dump(data)

    monkeypatch.setattr(cases_module, "_dump", meanwhile)
    with pytest.raises(FileExistsError):
        save_facts(_facts(1), tmp_path)
    assert path.read_text(encoding="utf-8") == "mine"
    assert [p.name for p in path.parent.iterdir()] == ["facts.yaml"]


def test_a_failed_save_leaves_no_half_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "link", boom)
    with pytest.raises(OSError):
        save_facts(_facts(1), tmp_path)
    assert list((tmp_path / "cases" / "capital-raising-001").iterdir()) == []


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("case_id: [", "not valid YAML"),
        ("- a list", "facts.yaml"),
        (
            "case_id: capital-raising-001\nreviewed: true\nmust_include:\n"
            "- {id: a, fact: x, figures: [0.42]}\nmust_not_include: []\n",
            "figures",
        ),
        (
            "case_id: capital-raising-002\nreviewed: true\nmust_include:\n"
            "- {id: a, fact: x, figures: []}\nmust_not_include: []\n",
            "case_id",
        ),
        (
            "case_id: capital-raising-001\nreviewed: true\nmust_include:\n"
            "- {id: a, fact: x, figures: []}\nmust_not_include: []\nreveiwed: true\n",
            "reveiwed",
        ),
    ],
)
def test_a_bad_edit_names_the_file_and_the_problem(tmp_path: Path, text: str, message: str) -> None:
    path = _write_facts(tmp_path, text)
    with pytest.raises(CasesError, match=message) as error:
        load_facts(_case(), tmp_path, long_doc_pages=20)
    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"case_id": "../x"},
        {"case_id": "a/b"},
        {"filename": "../x.pdf"},
        {"filename": "a\\b.pdf"},
        {"filename": "/etc/passwd"},
        {"filename": "C:x.pdf"},
        {"filename": ".."},
        {"kind": "gossip"},
    ],
)
def test_manifest_entries_cannot_leave_their_folders(changes: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        _case(**changes)  # type: ignore[arg-type]


def test_case_id_in_a_path_is_checked(tmp_path: Path) -> None:
    facts = _facts(1).model_copy(update={"case_id": "../../escape"})
    with pytest.raises(CasesError):
        save_facts(facts, tmp_path)


def test_manifest_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "manifest.yaml"
    for cases in ([], [_case(), _case("scanned-001", sha256="1" * 64, kind="scanned")]):
        save_manifest(path, cases)
        assert load_manifest(path) == cases


@pytest.mark.parametrize("text", ["", "a: 1", "- {case_id: x-001}"])
def test_a_bad_manifest_is_reported(tmp_path: Path, text: str) -> None:
    path = tmp_path / "manifest.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CasesError, match="manifest.yaml"):
        load_manifest(path)


def test_a_missing_manifest_is_an_error_not_an_empty_set(tmp_path: Path) -> None:
    with pytest.raises(CasesError, match="manifest.yaml"):
        load_manifest(tmp_path / "manifest.yaml")


def test_repeated_case_ids_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "manifest.yaml"
    save_manifest(path, [_case(), _case()])
    with pytest.raises(CasesError, match="capital-raising-001"):
        load_manifest(path)


def test_verify_dataset_detects_missing_files_and_sha_mismatch(tmp_path: Path) -> None:
    (tmp_path / "good.pdf").write_bytes(b"good")
    (tmp_path / "changed.pdf").write_bytes(b"new content")
    cases = [
        _case("scanned-001", filename="good.pdf", sha256=hashlib.sha256(b"good").hexdigest()),
        _case("scanned-002", filename="changed.pdf"),
        _case("scanned-003", filename="gone.pdf"),
    ]
    problems = verify_dataset(cases, tmp_path)
    assert len(problems) == 2
    assert "scanned-002" in problems[0] and "SHA-256" in problems[0]
    assert "scanned-003" in problems[1] and "missing" in problems[1]


def test_the_committed_cases_load() -> None:
    for case in load_manifest(ROOT / "evals" / "manifest.yaml"):
        load_facts(case, ROOT / "evals", long_doc_pages=20)


def test_the_same_pdf_cannot_be_two_cases(tmp_path: Path) -> None:
    """Else one easy PDF, listed 30 times, would be all the evidence the gate asks for."""
    path = tmp_path / "manifest.yaml"
    cases = [_case(f"results-{n:03}", sha256=c * 64) for n, c in enumerate("abca", start=1)]
    text = yaml.safe_dump([case.model_dump() for case in cases])
    path.write_text(text, encoding="utf-8")
    with pytest.raises(CasesError, match="same PDF.*results-001, results-004"):
        load_manifest(path)
    # The same hash in capitals is the same PDF.
    path.write_text(text.replace("a" * 64, "A" * 64, 1), encoding="utf-8")
    with pytest.raises(CasesError, match="same PDF.*results-001, results-004"):
        load_manifest(path)
