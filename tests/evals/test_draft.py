"""`eval draft-facts`, against a scripted client."""

import hashlib
from pathlib import Path

import pytest
from tests.fixtures.pdfs import make_scanned_pdf, make_text_pdf

from pdfsum.evals.cases import EvalCase, load_facts
from pdfsum.evals.draft import DraftFact, FactsDraft, draft_cases
from pdfsum.llm.base import CallMeta, LLMTimeoutError, SchemaError, Usage
from pdfsum.llm.fake import FakeLLMClient

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
MODEL = "judge-model"
PAGE = "XYZ raises $25.0 million in a placement at $0.42 per share, a 12% discount."


@pytest.fixture
def evals(tmp_path: Path) -> Path:
    (tmp_path / "dataset").mkdir()
    return tmp_path / "evals"


def _case(evals: Path, case_id: str, pages: int = 1, *, scanned: bool = False) -> EvalCase:
    path = evals.parent / "dataset" / f"{case_id}.pdf"
    if scanned:
        make_scanned_pdf(path, pages)
    else:
        make_text_pdf(path, [PAGE] * pages)
    return EvalCase(
        case_id=case_id,
        filename=path.name,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        kind="capital-raising",
        pages=pages,
    )


def _draft(*facts: DraftFact, traps: list[str] | None = None) -> FactsDraft:
    items = list(facts) or [DraftFact(id="amount", fact="Raises $25.0 million", figures=["$25.0m"])]
    return FactsDraft(must_include=items, must_not_include=traps or [])


def _run(
    cases: list[EvalCase], client: FakeLLMClient, evals: Path, out: list[str] | None = None
) -> list[str]:
    lines: list[str] = [] if out is None else out
    return draft_cases(
        cases,
        client,
        MODEL,
        evals_dir=evals,
        dataset_dir=evals.parent / "dataset",
        prompt_version="v1",
        prompts_dir=PROMPTS,
        long_doc_pages=20,
        echo=lines.append,
    )


def test_draft_facts_writes_unreviewed_yaml(evals: Path) -> None:
    case = _case(evals, "capital-raising-001", pages=2)
    client = FakeLLMClient([_draft(traps=["Says the SPP has raised money", "  "])])

    assert _run([case], client, evals) == []

    facts = load_facts(case, evals, long_doc_pages=20)
    assert facts is not None
    assert facts.reviewed is False
    assert facts.case_id == "capital-raising-001"
    assert facts.must_not_include == ["Says the SPP has raised money"]
    text = (evals / "cases" / case.case_id / "facts.yaml").read_text(encoding="utf-8")
    assert "reviewed: true" in text.split("case_id:")[0]  # the comment says what to do
    assert "Not found" not in text
    call = client.calls[0]
    assert call.model == MODEL and call.kind == "judge"
    assert call.pdf is not None and (call.pdf.first_page, call.pdf.last_page) == (1, 2)
    assert '"max_must_include": 8' in call.prompt


def test_reviewed_cannot_come_from_the_model(evals: Path) -> None:
    assert "reviewed" not in FactsDraft.model_fields
    assert "case_id" not in FactsDraft.model_fields


def test_code_repairs_fact_ids(evals: Path) -> None:
    case = _case(evals, "capital-raising-001")
    items = [
        DraftFact(id=i, fact=f"Fact {n}", figures=[])
        for n, i in enumerate(["amount", "amount", "", "Bad Id!", "fact-1"])
    ]
    _run([case], FakeLLMClient([_draft(*items)]), evals)
    facts = load_facts(case, evals, long_doc_pages=20)
    assert facts is not None
    ids = [f.id for f in facts.must_include]
    assert ids[0] == "amount" and ids[4] == "fact-1"
    assert len(set(ids)) == 5
    assert all(i.startswith("fact-") for i in ids[1:4])


def test_an_existing_answer_key_is_never_touched(evals: Path) -> None:
    case = _case(evals, "capital-raising-001")
    path = evals / "cases" / case.case_id / "facts.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("edited by hand: even if broken", encoding="utf-8")
    client = FakeLLMClient([])
    assert _run([case], client, evals) == []
    assert client.calls == []
    assert path.read_text(encoding="utf-8") == "edited by hand: even if broken"


def test_figures_not_in_the_pdf_are_pointed_out(evals: Path) -> None:
    case = _case(evals, "capital-raising-001")
    fact = DraftFact(id="a", fact="Raises $30 million at 42c", figures=["$30m", "12%"])
    out: list[str] = []
    assert _run([case], FakeLLMClient([_draft(fact)]), evals, out) == []
    printed = "\n".join(out)
    assert "$30" in printed and "12%" not in printed and "42c" not in printed
    text = (evals / "cases" / case.case_id / "facts.yaml").read_text(encoding="utf-8")
    assert "# Not found in the PDF text" in text and "$30" in text


def test_a_scanned_pdf_says_the_figures_were_not_checked(evals: Path) -> None:
    case = _case(evals, "scanned-001", scanned=True)
    out: list[str] = []
    assert _run([case], FakeLLMClient([_draft()]), evals, out) == []
    assert "could not be checked" in "\n".join(out)


def test_a_bad_answer_is_asked_once_more(evals: Path) -> None:
    case = _case(evals, "capital-raising-001")
    too_many = _draft(*[DraftFact(id=f"f{n}", fact="x", figures=[]) for n in range(9)])
    client = FakeLLMClient([too_many, _draft()])
    assert _run([case], client, evals) == []
    assert len(client.calls) == 2
    assert "at most 8" in client.calls[1].prompt


@pytest.mark.parametrize("count", [9, 0])
def test_an_answer_outside_the_limits_twice_fails_the_case(evals: Path, count: int) -> None:
    case = _case(evals, "capital-raising-001")
    bad = FactsDraft(
        must_include=[DraftFact(id=f"f{n}", fact="x", figures=[]) for n in range(count)],
        must_not_include=[],
    )
    client = FakeLLMClient([bad, bad])
    assert _run([case], client, evals) == [case.case_id]
    assert len(client.calls) == 2
    assert load_facts(case, evals, long_doc_pages=20) is None


def test_a_long_document_may_have_twenty_facts(evals: Path) -> None:
    case = _case(evals, "annual-report-001", pages=21)
    draft = _draft(*[DraftFact(id=f"f{n}", fact="x", figures=[]) for n in range(20)])
    assert _run([case], FakeLLMClient([draft]), evals) == []


def test_one_failure_does_not_stop_the_others(evals: Path) -> None:
    cases = [_case(evals, f"results-00{n}", pages=1) for n in range(1, 6)]
    cases[1] = _case(evals, "results-002", pages=3)  # over the client's page limit
    (evals.parent / "dataset" / "results-004.pdf").write_bytes(b"changed")
    usage = CallMeta(Usage(1, 1, 0), MODEL, "fake", 1)
    client = FakeLLMClient(
        [
            LLMTimeoutError("timed out"),  # results-001
            SchemaError("no", "not JSON", call=usage),  # results-003, twice
            SchemaError("no", "not JSON", call=usage),
            _draft(),  # results-005
        ],
        max_pages=2,
    )
    out: list[str] = []
    failed = _run(cases, client, evals, out)
    assert failed == ["results-001", "results-002", "results-003", "results-004"]
    assert load_facts(cases[4], evals, long_doc_pages=20) is not None
    printed = "\n".join(out)
    assert "too large" in printed and "SHA-256" in printed and "timed out" in printed
