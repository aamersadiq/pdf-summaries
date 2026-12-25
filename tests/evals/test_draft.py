"""`eval draft-facts`, against a scripted client."""

import hashlib
from pathlib import Path
from typing import Any

import pytest
from tests.fixtures.pdfs import make_scanned_pdf, make_text_pdf

from pdfsum.evals import draft as draft_module
from pdfsum.evals.cases import EvalCase, load_facts
from pdfsum.evals.draft import DraftFact, DraftRun, FactsDraft, draft_cases
from pdfsum.llm.base import (
    CallMeta,
    LLMResult,
    LLMTimeoutError,
    PermanentLLMError,
    SchemaError,
    Usage,
)
from pdfsum.llm.costs import load_prices
from pdfsum.llm.fake import FakeLLMClient
from pdfsum.pdf.tools import PdfUnreadable
from pdfsum.summarise.summariser import CallRecord

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
MODEL = "claude-opus-5-5"
PRICES = load_prices(Path(__file__).resolve().parents[2] / "config" / "prices.yaml")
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


class Recorder:
    """Stands in for the database: the rows each case would write."""

    def __init__(self, error: Exception | None = None) -> None:
        self.cases: list[tuple[str, list[CallRecord]]] = []
        self.error = error

    def __call__(self, case_id: str, calls: list[CallRecord]) -> None:
        if self.error:
            raise self.error
        self.cases.append((case_id, list(calls)))


def _run(
    cases: list[EvalCase], client: FakeLLMClient, evals: Path, out: list[str] | None = None
) -> list[str]:
    return _draft_run(cases, client, evals, out).failed


def _draft_run(
    cases: list[EvalCase],
    client: FakeLLMClient,
    evals: Path,
    out: list[str] | None = None,
    record: Recorder | None = None,
) -> DraftRun:
    lines: list[str] = [] if out is None else out
    return draft_cases(
        cases,
        client,
        MODEL,
        evals_dir=evals,
        dataset_dir=evals.parent / "dataset",
        prompt_version="v2",
        prompts_dir=PROMPTS,
        long_doc_pages=20,
        prices=PRICES,
        record=record or Recorder(),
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
    assert call.model == MODEL and call.kind == "draft_facts"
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


def _paid(draft: FactsDraft, usage: Usage) -> LLMResult[FactsDraft]:
    return LLMResult(
        parsed=draft,
        raw=draft.model_dump_json(),
        usage=usage,
        latency_ms=5,
        model=MODEL,
        provider="anthropic",
        request_id="req_1",
    )


USAGE = Usage(1000, 200, 0)


def test_every_call_of_a_case_is_recorded(evals: Path) -> None:
    cases = [_case(evals, "results-001", pages=2), _case(evals, "results-002")]
    bad = CallMeta(USAGE, MODEL, "anthropic", 7, "req_0")
    client = FakeLLMClient(
        [
            SchemaError("no", "not JSON", call=bad),
            _paid(_draft(), USAGE),
            LLMTimeoutError("timed out"),
        ]
    )
    record = Recorder()

    run = _draft_run(cases, client, evals, record=record)

    assert [case_id for case_id, _ in record.cases] == ["results-001", "results-002"]
    first, second = record.cases[0][1]
    assert (first.kind, first.error_type, first.failed_call) == ("draft_facts", "SchemaError", bad)
    assert second.error is None and second.result is not None
    assert first.page_range == second.page_range == (1, 2)
    (timeout,) = record.cases[1][1]
    assert timeout.error_type == "LLMTimeoutError" and timeout.model == MODEL
    assert (run.calls, run.spend.input_tokens, run.spend.output_tokens) == (3, 2000, 400)
    assert run.spend.cost_usd > 0
    assert run.failed == ["results-002"] and not run.stopped


def test_an_answer_over_the_limit_is_recorded_as_a_paid_failure(evals: Path) -> None:
    case = _case(evals, "results-001")
    too_many = _draft(*[DraftFact(id=f"f{n}", fact="x", figures=[]) for n in range(9)])
    record = Recorder()
    run = _draft_run(
        [case],
        FakeLLMClient([_paid(too_many, USAGE), _paid(too_many, USAGE)]),
        evals,
        record=record,
    )
    calls = record.cases[0][1]
    assert [c.error_type for c in calls] == ["SchemaError", "SchemaError"]
    assert all(c.failed_call is not None and c.failed_call.usage == USAGE for c in calls)
    assert run.spend.input_tokens == 2000


def test_a_case_that_makes_no_call_records_nothing(evals: Path) -> None:
    record = Recorder()
    _draft_run(
        [_case(evals, "results-001", pages=3)],
        FakeLLMClient([], max_pages=2),
        evals,
        record=record,
    )
    assert record.cases == []


def test_a_cost_that_cannot_be_written_stops_the_run_and_keeps_the_draft(evals: Path) -> None:
    cases = [_case(evals, "results-001"), _case(evals, "results-002")]
    client = FakeLLMClient([_paid(_draft(), USAGE)])
    out: list[str] = []

    run = _draft_run(cases, client, evals, out, record=Recorder(ConnectionError("gone")))

    assert run.stopped and len(client.calls) == 1
    assert (run.drafted, run.failed, run.not_attempted) == (["results-001"], [], ["results-002"])
    assert load_facts(cases[0], evals, long_doc_pages=20) is not None
    printed = "\n".join(out)
    assert "COST NOT RECORDED" in printed and "results-001" in printed
    assert "1000 input" in printed and "200 output" in printed
    assert f"US${run.spend.cost_usd}" in printed


def test_an_unreadable_text_layer_costs_nothing(
    evals: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case(evals, "results-001")

    def broken(path: Path) -> list[str]:
        raise PdfUnreadable("corrupt")

    monkeypatch.setattr(draft_module, "page_texts", broken)
    client = FakeLLMClient([])
    assert _run([case], client, evals) == ["results-001"]
    assert client.calls == []


def test_dates_and_periods_are_checked_as_words(evals: Path) -> None:
    case = _case(evals, "results-001")
    path = evals.parent / "dataset" / case.filename
    make_text_pdf(path, ["Production starts 30  June in Q3 FY29, after the 2031 review. Up 12%."])
    case = case.model_copy(update={"sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    figures = ["30 june", "Q3 FY29", "2031", "1 July", "Q4 FY29", "2032", "Q3 FY2", "$12"]
    out: list[str] = []
    _run([case], FakeLLMClient([_draft(DraftFact(fact="x", figures=figures))]), evals, out)
    (line,) = [line for line in out if "Not found" in line]
    assert line.endswith(": 1 July, Q4 FY29, 2032, Q3 FY2")
    text = (evals / "cases" / case.case_id / "facts.yaml").read_text(encoding="utf-8")
    for place in (text, "\n".join(out)):
        assert "unit" in place and "sign" in place  # says what is not checked
        assert "only where it is listed in figures" in place


def test_an_interrupted_case_keeps_the_calls_that_ended(evals: Path) -> None:
    class Interrupted(FakeLLMClient):
        def generate(self, **kw: Any) -> Any:
            if self.calls:
                raise KeyboardInterrupt
            return super().generate(**kw)

    used = CallMeta(Usage(100, 5, 0), MODEL, "anthropic", 7, "req_1")
    client = Interrupted([SchemaError("{oops", "not JSON", call=used)])
    recorder = Recorder()
    with pytest.raises(KeyboardInterrupt):
        _draft_run([_case(evals, "capital-raising-001")], client, evals, record=recorder)
    ((case_id, calls),) = recorder.cases
    assert case_id == "capital-raising-001" and [c.failed_call for c in calls] == [used]


def test_an_interrupted_case_says_which_cost_is_lost(evals: Path) -> None:
    class Interrupted(FakeLLMClient):
        def generate(self, **kw: Any) -> Any:
            if self.calls:
                raise KeyboardInterrupt
            return super().generate(**kw)

    used = CallMeta(Usage(100, 5, 0), MODEL, "anthropic", 7, "req_1")
    client = Interrupted([SchemaError("{oops", "not JSON", call=used)])
    out: list[str] = []
    with pytest.raises(KeyboardInterrupt):
        _draft_run(
            [_case(evals, "capital-raising-001")], client, evals, out, Recorder(OSError("gone"))
        )
    assert "COST NOT RECORDED: 1 call(s) for capital-raising-001" in "\n".join(out)


def test_a_refused_draft_keeps_what_it_used(evals: Path) -> None:
    used = CallMeta(Usage(100, 5, 0), MODEL, "anthropic", 7, "req_1")
    client = FakeLLMClient([PermanentLLMError("refusal", call=used)])
    run = _draft_run([_case(evals, "capital-raising-001")], client, evals)
    assert run.calls == 1 and run.spend.input_tokens == 100
