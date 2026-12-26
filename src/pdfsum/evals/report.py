"""The report of an eval run, for a reader who is new to evaluating language models.

Postgres is the record; this file is for reading. Text that a model wrote (claims, facts, errors)
is put on one line and escaped, so it cannot break the page.
"""

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from pdfsum.evals.baseline import SharedCases
from pdfsum.evals.budget import Budget
from pdfsum.evals.case_run import CaseRun, ModelNames
from pdfsum.evals.cases import EVALS_DIR, write_atomic
from pdfsum.evals.gate import (
    GATE_PROVIDER,
    GateResult,
    RunAggregate,
    compare,
    measures,
    show,
)
from pdfsum.evals.judge_call import shorten
from pdfsum.evals.thresholds import Thresholds

REPORTS_DIR = EVALS_DIR / "reports"
_MAX_TEXT = 400

_MEANING = {
    "Model provider": "Who made the summaries. Only Claude is used for real, so only Claude counts",
    "Reviewed cases": "Cases whose answer key a person has checked. Fewer say too little",
    "Cases run": "Every case of the test set has to be tried",
    "Reviewed cases with an error": "Cases that could not be measured in full",
    "Average faithfulness": "1 to 5: is everything in the summary also in the PDF? 5 is best",
    "Lowest faithfulness": "The worst single case, so that one bad summary cannot hide",
    "Average coverage": "0 to 1: the share of the answer key's facts that the summaries include",
    "Format check": "Summaries with the agreed shape (headline, 3 to 6 key points and so on)",
    "Numbers check": "Summaries whose every number is in the PDF. PDFs without text are left out",
    "Forbidden statements": "Known mistakes from the answer keys that a summary made",
}


class RescoredFrom(NamedTuple):
    """The earlier run whose saved summaries and marks a re-score used."""

    run_id: UUID
    run_name: str


class RunReport(NamedTuple):
    run_id: UUID
    run_name: str
    models: ModelNames
    prompt_version: str
    judge_prompt_version: str
    started: datetime
    seconds: float
    thresholds: Thresholds
    reviewed: RunAggregate
    unreviewed: RunAggregate
    shared: SharedCases
    gate: GateResult
    cases: Sequence[CaseRun]
    not_run: Sequence[str]
    budget: Budget | None
    """None: no model could be called."""
    rescored_from: RescoredFrom | None = None


def verdict(provider: str, gate: GateResult) -> str:
    """The result in a word or two. A local trial run is no failure: it was never in the race."""
    if provider != GATE_PROVIDER:
        return "TRIAL RUN (cannot pass: only Claude runs count)"
    return "PASSED" if gate.passed else "FAILED"


def one_line(text: str) -> str:
    line = shorten(text, _MAX_TEXT)
    for mark in ("\\", "`", "*", "_", "[", "]", "|"):
        line = line.replace(mark, f"\\{mark}")
    return line.replace("&", "&amp;").replace("<", "&lt;")


def _table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = [head, ["---"] * len(head), *rows]
    return [f"| {' | '.join(line)} |" for line in lines]


def _why(report: RunReport) -> list[str]:
    provider, gate = report.models.provider, report.gate
    if gate.passed:
        lines = ["Every limit in the table below holds."]
        if missed := len(report.shared.left_out):
            lines += [
                "",
                f"Look at this before you accept it: {missed} case(s) of the last accepted run "
                "were not compared. They are listed below.",
            ]
        return lines
    if provider == GATE_PROVIDER:
        return ["Why:", "", *(f"- {one_line(reason)}" for reason in gate.reasons)]
    lines = [
        f"This run used {provider}, to try things out for free. Such a run always ends like this; "
        "nothing is wrong. The measures below are for your information. To decide about a prompt "
        "or model, run it with `--provider anthropic`."
    ]
    # The provider's own reason is said above already.
    others = [reason for reason in gate.reasons if "only Claude runs count" not in reason]
    if others:
        lines += ["", "A Claude run with these results would not have passed either:", ""]
        lines += [f"- {one_line(reason)}" for reason in others]
    return lines


def _findings(run: CaseRun) -> list[str]:
    """What went wrong in one case, in words."""
    found = []
    if run.error is not None:
        found.append(f"Error, not fully measured: {one_line(run.error)}")
    for check in run.checks:
        if check.status != "fail":
            continue
        if check.name == "numbers":
            for missing in check.details["missing"]:
                where = missing["where"].replace("_", " ")
                found.append(
                    f"Number not found in the PDF: {one_line(missing['text'])} (in the {where})"
                )
        elif check.name == "tone":
            words = one_line(", ".join(check.details["words"]))
            found.append(f"Advice or opinion words (for information, not a limit): {words}")
        else:
            found += [f"Format: {one_line(problem)}" for problem in check.details["problems"]]
    if run.grade is not None and run.grade.faithfulness < 5:
        found.append(f"Faithfulness {run.grade.faithfulness} of 5. {one_line(run.grade.notes)}")
        found += [
            f"Not supported by the PDF: {one_line(claim)}" for claim in run.grade.unsupported_claims
        ]
    found += [f"Missing fact: {one_line(fact)}" for fact in run.missing_facts]
    if run.coverage is not None:
        found += [
            f"Says something it must not: {one_line(hit)}"
            for hit in run.coverage.must_not_include_hits
        ]
    return found


def _case_table(cases: Sequence[CaseRun]) -> list[str]:
    def row(run: CaseRun) -> list[str]:
        result = run.result
        return [
            result.case_id,
            show(result.faithfulness),
            show(result.coverage),
            *(s.replace("_", " ") for s in (result.format, result.numbers, result.tone)),
            "yes" if result.error is not None else "",
        ]

    head = ("Case", "Faithfulness", "Coverage", "Format", "Numbers", "Tone", "Error")
    return _table(head, [row(run) for run in cases])


def _case_findings(cases: Sequence[CaseRun]) -> list[str]:
    lines: list[str] = []
    for run in cases:
        if found := _findings(run):
            kind = run.to_run.case.kind
            lines += [f"### {run.case_id} ({kind})", "", *(f"- {line}" for line in found), ""]
    return lines


def _what_was_done(report: RunReport) -> list[str]:
    if (old := report.rescored_from) is not None:
        return [
            f"This is a re-score of {one_line(old.run_name)} (run id {old.run_id}). No model was "
            "called. The summaries and the judge's marks are the ones saved in that run. Only the "
            "checks by code (shape, numbers, tone) were done again, with today's code, and the "
            "result was held to today's limits.",
        ]
    return [
        "Each PDF of the test set was summarised with the prompt and model below. Code checked the "
        "summary's shape and numbers. Then a second model, the judge, compared it with the PDF and "
        "with the answer key: the facts a person says a good summary must have.",
    ]


def _cost_and_time(report: RunReport) -> list[str]:
    budget = report.budget
    if budget is None:
        cost = ["- Cost: US$0. No model was called; what the earlier run cost is in its own report"]
    else:
        cost = [
            f"- Cost: US${budget.spent_usd:.4f} (limit US${budget.limit_usd})",
            f"- Model calls: {budget.calls}, with {budget.input_tokens} input tokens and "
            f"{budget.output_tokens} output tokens",
        ]
    return [
        *cost,
        f"- Started {report.started:%Y-%m-%d %H:%M} UTC, took {report.seconds / 60:.1f} minutes",
    ]


def render_report(report: RunReport) -> str:
    models, thresholds = report.models, report.thresholds
    reviewed = [run for run in report.cases if run.to_run.reviewed]
    others = [run for run in report.cases if not run.to_run.reviewed]

    lines = [
        f"# {verdict(models.provider, report.gate)}: {report.run_name}",
        "",
        *_why(report),
        "",
        "## What was done",
        "",
        *_what_was_done(report),
        "",
        f"- Summaries: {models.summary_model}, prompts {report.prompt_version}",
        f"- Judge: {models.judge_model}, prompts {report.judge_prompt_version}",
        f"- Run id: {report.run_id}",
        "",
        "## Measures",
        "",
        "Only cases with a checked answer key count here.",
        "",
        *_table(
            ("Measure", "What it says", "Limit", "Result", "Holds"),
            [
                (m.label, _MEANING[m.label], m.limit, m.result, "no" if m.problem else "yes")
                for m in measures(report.reviewed, thresholds)
            ],
        ),
        "",
        "## Compared with the last accepted run",
        "",
        one_line(report.shared.note),
        "",
    ]
    if report.shared.now is not None and report.shared.before is not None:
        lines += [
            *_table(
                ("Measure", "Last accepted run", "This run", "May drop by at most", "Holds"),
                [
                    (c.label, c.before, c.now, c.max_drop, "no" if c.problem else "yes")
                    for c in compare(report.shared.now, report.shared.before, thresholds)
                ],
            ),
            "",
        ]
    if report.shared.left_out:
        lines += [
            "These cases counted in the last accepted run and were not compared this time. Check "
            "that each one is meant to be missing: a run can also get better by losing its hard "
            "cases.",
            "",
            *(f"- {item.case_id}: {item.reason}" for item in report.shared.left_out),
            "",
        ]
    lines += ["## Cases with a checked answer key", ""]
    if reviewed:
        found = _case_findings(reviewed)
        lines += [*_case_table(reviewed), ""]
        lines += found or ["No problem was found in any of them.", ""]
    else:
        lines += ["There are none.", ""]
    if others:
        lines += [
            "## Cases whose answer key nobody has checked yet",
            "",
            "These neither help nor hurt the result. Check the answer key and set `reviewed: true` "
            f"to make a case count. Their average faithfulness is "
            f"{show(report.unreviewed.avg_faithfulness)} and their average coverage "
            f"{show(report.unreviewed.avg_coverage)}.",
            "",
            *_case_table(others),
            "",
            *_case_findings(others),
        ]
    if report.not_run:
        lines += ["## Cases that were not finished", "", ", ".join(report.not_run), ""]
    lines += ["## Cost and time", "", *_cost_and_time(report), ""]
    if report.gate.passed:
        lines += [
            "## Next step",
            "",
            "To make this run the one that later runs are compared with:",
            "",
            f"    docker compose run --rm eval accept {report.run_id}",
            "",
        ]
    return "\n".join(lines)


def write_report(folder: Path, run_name: str, text: str) -> Path:
    """Write the file whole or not at all, and never over another one."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{run_name}.md"
    write_atomic(path, text, overwrite=False)
    return path
