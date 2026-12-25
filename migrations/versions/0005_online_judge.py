"""The online judge's queue, and when a summary was held for review

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("judge_after", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "documents",
        sa.Column("judge_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("documents", sa.Column("held_at", sa.DateTime(timezone=True), nullable=True))
    # Until now only the save could hold a summary, so that is when these were held.
    op.execute(
        "UPDATE documents SET held_at = completed_at"
        " WHERE status = 'success' AND review_state = 'pending_review'"
    )
    op.create_index(
        "ix_documents_judge_after",
        "documents",
        ["judge_after"],
        postgresql_where=sa.text("judge_after IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_documents_judge_after", table_name="documents")
    op.drop_column("documents", "held_at")
    op.drop_column("documents", "judge_attempts")
    op.drop_column("documents", "judge_after")
