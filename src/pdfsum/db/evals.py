"""``eval_results`` rows of one live document: its checks, its judge grade and any takedown."""

from typing import Any
from uuid import UUID

from sqlalchemy import Connection, insert

from pdfsum.checks.checks import CheckResult
from pdfsum.db.schema import eval_results


def save_check_results(conn: Connection, doc_id: UUID, results: list[CheckResult]) -> None:
    """Write one row per check, whatever its status.

    ``passed`` is true for ``pass``, false for ``fail`` and NULL for ``unverifiable``. The
    row has no eval run and no test case: it belongs to a live document. The caller's
    transaction decides whether the rows stay.
    """
    if not results:
        return
    conn.execute(
        insert(eval_results),
        [
            {
                "document_id": doc_id,
                "check_name": result.name,
                "passed": None if result.status == "unverifiable" else result.status == "pass",
                "details": {"status": result.status, **result.details},
            }
            for result in results
        ],
    )


def save_grade(
    conn: Connection,
    doc_id: UUID,
    score: int | None,
    details: dict[str, Any],
    passed: bool | None = None,
) -> None:
    """Write the online judge's ``faithfulness`` row. No score and ``passed`` NULL: the summary
    could not be graded, and ``details["reason"]`` says why."""
    conn.execute(
        insert(eval_results).values(
            document_id=doc_id,
            check_name="faithfulness",
            score=score,
            passed=passed,
            details=details,
        )
    )


def save_takedown(conn: Connection, doc_id: UUID, name: str, details: dict[str, Any]) -> None:
    """Keep that a person took the summary down. No later decision or rerun removes this row."""
    conn.execute(
        insert(eval_results).values(
            document_id=doc_id, check_name=name, passed=False, details=details
        )
    )
