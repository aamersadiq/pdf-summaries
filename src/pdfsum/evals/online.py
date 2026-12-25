"""The online judge: a second model grades a sample of the saved summaries.

The worker decides once per summary (``should_judge``) and stores the decision with it, in
``documents.judge_after``. When it has no document to summarise it calls ``judge_next``, which
grades at most one. Whatever happens here, the document's status stays as it is and nothing is
raised; a failed attempt is tried again after a while, up to ``MAX_ATTEMPTS`` in all.

``keep_going`` is called right before each request. The worker beats its heartbeat there, and
returns False once it has been told to stop: then no request is made.
"""

import random
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal, NamedTuple

import structlog
from sqlalchemy import Engine

from pdfsum.config import Settings
from pdfsum.db.evals import save_grade
from pdfsum.db.judging import (
    JudgeClaim,
    claim_for_judging,
    close,
    close_used_up,
    give_back,
    lock_claimed,
    try_again,
)
from pdfsum.db.llm_calls import record_calls
from pdfsum.db.schema import ReviewState
from pdfsum.evals.judge import Faithfulness, judge_faithfulness
from pdfsum.limits import CONNECT_TIMEOUT_SECONDS, LOCK_RENEW_SECONDS
from pdfsum.llm.base import LLMClient, PermanentLLMError, SchemaError, TransientLLMError
from pdfsum.llm.costs import Prices, cost_usd, load_prices
from pdfsum.llm.factory import make_llm_client
from pdfsum.pdf.tools import PdfUnreadable, page_count
from pdfsum.review.service import hold_for_review
from pdfsum.summarise.schema import Summary
from pdfsum.summarise.summariser import CallRecord
from pdfsum.tracing.tracer import GenerationHandle, TraceHandle, Tracer

log = structlog.get_logger()

FAITHFULNESS = "faithfulness"
"""The check name in ``eval_results`` and ``review_reasons``, and the Langfuse score."""
HOLD_AT = 3
"""A score of this or below takes the summary down until a person has decided."""
ATTEMPTS_USED_UP = "attempts_used_up"
RETRY_DELAYS = (timedelta(minutes=5), timedelta(minutes=30))
"""The wait after the first and the second failed attempt (and any later one), so that a few
minutes of provider trouble do not end the grading."""
_MAX_REASON = 200


@dataclass(frozen=True)
class Judge:
    """The judge model, its prices, and the dice for the sample."""

    client: LLMClient
    model: str
    prices: Prices
    rng: random.Random = field(default_factory=random.Random)


def make_judge(settings: Settings) -> Judge | None:
    """The judge for ``LLM_PROVIDER``. The fake provider has none."""
    if settings.llm_provider == "fake":
        return None
    client, model = make_llm_client(settings, "judge")
    return Judge(client, model, load_prices(settings.prices_file))


def should_judge(rng: random.Random, sample_rate: float, numbers_status: str) -> bool:
    """Whether to grade a summary: always if its numbers could not be checked, else by chance.

    ``random()`` is at least 0 and below 1, so the rates 0 and 1 mean never and always.
    """
    return numbers_status == "unverifiable" or rng.random() < sample_rate


def judge_lock_seconds(settings: Settings) -> float:
    """How long a claimed summary is kept from other workers.

    Longer than one attempt can take: the judge sends two requests, the size check and the
    grading, and each may run for ``LLM_TIMEOUT_SECONDS`` plus the connect timeout. So the
    lock never has to be renewed.
    """
    two_requests = 2 * (settings.llm_timeout_seconds + CONNECT_TIMEOUT_SECONDS)
    return max(settings.lock_ttl_seconds, two_requests + LOCK_RENEW_SECONDS)


def judge_next(
    engine: Engine,
    tracer: Tracer,
    judge: Judge,
    settings: Settings,
    keep_going: Callable[[], bool],
) -> bool:
    """Grade the summary that is due longest, if any. True if that took it down. Never raises."""
    try:
        with engine.begin() as conn:
            for doc_id in close_used_up(conn, settings.max_attempts):
                save_grade(conn, doc_id, None, _not_graded(judge, settings, ATTEMPTS_USED_UP))
                log.error("judge_not_graded", document_id=str(doc_id), reason=ATTEMPTS_USED_UP)
        with engine.begin() as conn:
            claim = claim_for_judging(conn, judge_lock_seconds(settings), settings.max_attempts)
        if claim is None:
            return False
        return judge_saved_document(engine, tracer, judge, settings, claim, keep_going)
    except Exception:
        log.exception("judge_failed", stage="judge")
        return False


def judge_saved_document(
    engine: Engine,
    tracer: Tracer,
    judge: Judge,
    settings: Settings,
    claim: JudgeClaim,
    keep_going: Callable[[], bool],
) -> bool:
    """One attempt to grade one claimed summary. True if it was taken down for review.

    The database commits first. Only then is the score sent to Langfuse, on the document's
    own trace; the judge's call has a ``judge-summary`` trace in the same session.
    """
    with (
        structlog.contextvars.bound_contextvars(
            document_id=str(claim.id), judge_attempt=claim.attempt
        ),
        tracer.judge_trace(
            document_id=claim.id,
            document_trace_id=claim.trace_id,
            asx_id=claim.asx_id,
            attempt=claim.attempt,
            provider=judge.client.provider,
            model=judge.model,
            prompt_version=settings.judge_prompt_version,
            sha256=claim.content_sha256,
            original_name=claim.original_name,
        ) as trace,
        structlog.contextvars.bound_contextvars(trace_id=trace.trace_id)
        if trace.trace_id
        else nullcontext(),
    ):
        answer = _ask(judge, settings, claim, trace, keep_going)
        stored = _store_or_retry(engine, judge, settings, claim, answer)
        if stored.outcome == "graded" and answer.grade is not None:
            trace.finish("graded", output=answer.grade.model_dump())
            _post_score(tracer, claim, answer.grade)
        elif stored.outcome == "summary_changed":
            trace.finish("summary_changed", error="the document changed during the judge call")
        elif stored.outcome == "stopped":
            trace.finish("stopped")
        else:
            trace.finish("failed", error=stored.reason)
            trace.update(will_retry=stored.outcome == "again")
    return stored.taken_down


# --- the model call ---


class _Answer(NamedTuple):
    """What one attempt gave: a grade, or the reason there is none."""

    grade: Faithfulness | None = None
    reason: str = ""
    permanent: bool = False
    call: CallRecord | None = None
    """The model call, if one was made. A failed one may have been paid for too."""
    stopped: bool = False
    """The worker was told to stop before the call: this was no attempt."""


class _Stopping(Exception):
    """Internal: told to stop, right before a request."""


def _short(text: str) -> str:
    """One line of a readable length. A failed model call has its full error in ``llm_calls``."""
    line = " ".join(text.split())
    return line if len(line) <= _MAX_REASON else line[: _MAX_REASON - 3] + "..."


def _ask(
    judge: Judge,
    settings: Settings,
    claim: JudgeClaim,
    trace: TraceHandle,
    keep_going: Callable[[], bool],
) -> _Answer:
    """Call the judge once. Every error comes back as an answer without a grade."""
    trace.attach_pdf(claim.file_path)
    try:
        n_pages = page_count(claim.file_path)
    except FileNotFoundError:
        return _Answer(reason="file_missing", permanent=True)
    except PdfUnreadable as exc:
        return _Answer(reason=exc.reason, permanent=True)
    except OSError as exc:  # a lock or a share hiccup
        return _Answer(reason=_short(f"file_unreadable: {exc}"))
    trace.update(page_count=n_pages)

    pages = (1, n_pages)
    started: list[GenerationHandle] = []

    def before_call(prompt: str) -> None:
        if not keep_going():
            raise _Stopping
        started.append(
            trace.generation("judge", model=judge.model, prompt=prompt, pages=pages, kind="judge")
        )

    def failed(exc: Exception, reason: str, *, permanent: bool = False) -> _Answer:
        if not started:  # no model call was made
            return _Answer(reason=_short(reason), permanent=permanent)
        schema = exc if isinstance(exc, SchemaError) else None
        used = schema.call if schema else None
        error_type = type(exc).__name__
        started[0].fail(
            str(exc),
            error_type,
            output=schema.raw if schema else None,
            call=used,
            cost_usd=cost_usd(used.model, used.usage, judge.prices, provider=used.provider)
            if used
            else None,
        )
        failed_call = record(started[0])._replace(
            error=str(exc), error_type=error_type, failed_call=used
        )
        return _Answer(reason=_short(reason), permanent=permanent, call=failed_call)

    def record(generation: GenerationHandle) -> CallRecord:
        return CallRecord(
            "judge",
            None,
            pages,
            None,
            None,
            model=judge.model,
            trace_id=generation.trace_id,
            observation_id=generation.observation_id,
        )

    if not keep_going():  # the size check is a request too
        return _Answer(stopped=True)
    try:
        result = judge_faithfulness(
            judge.client,
            judge.model,
            claim.file_path,
            n_pages,
            Summary.model_validate(claim.summary_json),
            prompt_version=settings.judge_prompt_version,
            prompts_dir=settings.prompts_dir,
            before_call=before_call,
        )
    except _Stopping:
        return _Answer(stopped=True)
    except PermanentLLMError as exc:
        return failed(exc, exc.reason, permanent=True)
    except (TransientLLMError, SchemaError) as exc:
        return failed(exc, f"{type(exc).__name__}: {exc}")
    except Exception as exc:
        log.exception("judge_crashed", stage="judge")
        return failed(exc, f"{type(exc).__name__}: {exc}")
    started[0].succeed(
        result, cost_usd(result.model, result.usage, judge.prices, provider=result.provider)
    )
    return _Answer(grade=result.parsed, call=record(started[0])._replace(result=result))


# --- the database ---


class _Stored(NamedTuple):
    outcome: Literal["graded", "again", "not_graded", "summary_changed", "stopped"]
    reason: str = ""
    taken_down: bool = False


def _judged_by(judge: Judge, settings: Settings) -> dict[str, Any]:
    return {"judge_model": judge.model, "judge_prompt_version": settings.judge_prompt_version}


def _not_graded(judge: Judge, settings: Settings, reason: str) -> dict[str, Any]:
    return {"status": "not_graded", "reason": reason, **_judged_by(judge, settings)}


def _store_or_retry(
    engine: Engine, judge: Judge, settings: Settings, claim: JudgeClaim, answer: _Answer
) -> _Stored:
    """Store the answer; if that fails, once more, because the grade was paid for and may be a
    low one. If the database refuses it again, the attempt has failed: never a pass."""
    score = answer.grade.faithfulness if answer.grade else None
    reason = answer.reason
    for _ in range(2):
        try:
            return _store(engine, judge, settings, claim, answer)
        except Exception as exc:
            log.exception("judge_result_not_saved", stage="judge", score=score)
            if answer.grade is not None:
                # Not the database's own message: it can hold the statement and its data.
                reason = f"not_saved: {type(exc).__name__} (the judge's score was {score})"
    if answer.stopped:
        # The claim's lock runs out by itself; only then is the summary due again.
        return _Stored("stopped")
    if answer.call is not None:  # the model was paid for
        try:
            with engine.begin() as conn:
                record_calls(
                    conn, claim.id, [answer.call], settings.judge_prompt_version, judge.prices
                )
        except Exception:
            log.exception("llm_calls_not_recorded", stage="judge", calls=1)
    try:
        failed = _Answer(reason=reason, permanent=answer.permanent)
        return _store(engine, judge, settings, claim, failed)
    except Exception:
        # The claim's lock runs out by itself, and the attempt has been counted.
        log.exception("judge_retry_not_saved", stage="judge")
        return _Stored("again", reason)


def _store(
    engine: Engine, judge: Judge, settings: Settings, claim: JudgeClaim, answer: _Answer
) -> _Stored:
    """The call, the grade, the hold and the end of the claim, in one transaction."""
    with engine.begin() as conn:
        row = lock_claimed(conn, claim)
        if answer.call is not None:
            record_calls(conn, claim.id, [answer.call], settings.judge_prompt_version, judge.prices)
        if row is None:
            stored = _Stored("summary_changed")
        elif answer.stopped:
            give_back(conn, claim)
            stored = _Stored("stopped")
        elif answer.grade is None:
            if answer.permanent or claim.attempt >= settings.max_attempts:
                save_grade(conn, claim.id, None, _not_graded(judge, settings, answer.reason))
                close(conn, claim.id)
                stored = _Stored("not_graded", answer.reason)
            else:
                delay = RETRY_DELAYS[min(claim.attempt, len(RETRY_DELAYS)) - 1]
                try_again(conn, claim.id, delay)
                stored = _Stored("again", answer.reason)
        else:
            score = answer.grade.faithfulness
            low = score <= HOLD_AT
            details = {
                **answer.grade.model_dump(exclude={"faithfulness"}),
                **_judged_by(judge, settings),
            }
            save_grade(
                conn, claim.id, score, {"status": "fail" if low else "pass", **details}, not low
            )
            # A person who has approved or rejected this summary outranks the judge.
            if low and row.review_state in (ReviewState.not_needed, ReviewState.pending_review):
                reason = {"check": FAITHFULNESS, "detail": {"score": score, **details}}
                hold_for_review(conn, claim.id, [*row.review_reasons, reason])
            close(conn, claim.id)
            stored = _Stored(
                "graded", taken_down=low and row.review_state == ReviewState.not_needed
            )
    _log_stored(stored, answer, None if row is None else str(row.review_state))
    return stored


def _log_stored(stored: _Stored, answer: _Answer, review_state: str | None) -> None:
    if stored.outcome == "summary_changed":
        log.warning(
            "judge_grade_discarded",
            stage="judge",
            score=answer.grade.faithfulness if answer.grade else None,
            hint="The document was summarised again, or another worker took over the grading.",
        )
    elif stored.outcome == "not_graded":
        log.error("judge_not_graded", stage="judge", reason=stored.reason)
    elif stored.outcome == "stopped":
        log.info("judge_stopped", stage="judge", hint="The next start grades this summary.")
    elif stored.outcome == "again":
        log.warning("judge_attempt_failed", stage="judge", error=stored.reason, will_retry=True)
    elif answer.grade is not None:
        score = answer.grade.faithfulness
        log.info("summary_judged", stage="judge", score=score, taken_down=stored.taken_down)
        if score <= HOLD_AT and review_state in (ReviewState.approved, ReviewState.rejected):
            log.warning(
                "low_grade_after_review",
                stage="judge",
                score=score,
                review_state=review_state,
                hint="A person has decided on this summary, so the grade changes nothing.",
            )


# --- in words ---


def describe_unsupported(claims: list[str]) -> str | None:
    """The unsupported claims in words (a score's comment). None if there are none."""
    return f"Not supported by the PDF: {'; '.join(claims)}" if claims else None


def _post_score(tracer: Tracer, claim: JudgeClaim, grade: Faithfulness) -> None:
    """Show the grade on the document's trace. Postgres has it already."""
    if claim.trace_id is None:
        return
    try:
        tracer.score(
            trace_id=claim.trace_id,
            name=FAITHFULNESS,
            value=float(grade.faithfulness),
            comment=describe_unsupported(grade.unsupported_claims),
        )
    except Exception as exc:
        log.warning("scores_not_posted", stage="judge", error=f"{type(exc).__name__}: {exc}")


def describe_grade(details: dict[str, Any], score: int | None) -> list[str]:
    """A stored grade (or why there is none) in readable lines, for ``pdfsum review show``."""
    by = f"(judge {details.get('judge_model')}, prompt {details.get('judge_prompt_version')})"
    if score is None:
        return [f"not graded: {details.get('reason')} {by}"]
    lines = [f"{score} out of 5 {by}"]
    if claims := describe_unsupported(details.get("unsupported_claims") or []):
        lines.append(claims)
    if tone := details.get("tone_issues"):
        lines.append(f"Tone: {'; '.join(tone)}")
    if notes := details.get("notes"):
        lines.append(f"Judge's notes: {notes}")
    return lines
