"""``eval_results`` rows. For now: the automatic checks of one document."""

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
