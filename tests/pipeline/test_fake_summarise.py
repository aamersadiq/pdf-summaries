"""The fake summariser never makes a publishable summary (no database needed)."""

from pathlib import Path
from uuid import uuid4

from pdfsum.db.documents import Claimed
from pdfsum.db.schema import ReviewState
from pdfsum.pipeline.worker import SavedSummary, fake_summarise


def test_fake_summarise_returns_pending_review_with_reason() -> None:
    claimed = Claimed(uuid4(), Path("x.pdf"), "02791234", 1, 7)
    saved = fake_summarise(claimed, Path("x.pdf"), 1)
    assert saved.review_state is ReviewState.pending_review
    assert [r["check"] for r in saved.review_reasons] == ["fake_summary"]
    assert "never publish" in saved.review_reasons[0]["detail"]


def test_saved_summary_defaults_to_pending_review_with_own_reasons_list() -> None:
    a = SavedSummary({}, "", "other", "m", "v")
    b = SavedSummary({}, "", "other", "m", "v")
    assert a.review_state is ReviewState.pending_review
    assert a.review_reasons == [] and a.review_reasons is not b.review_reasons
