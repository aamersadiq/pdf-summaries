"""What an eval run used, how it ended and who accepted it

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TEXT = ("run_name", "provider", "judge_model", "judge_prompt_version", "report_path")
_JSON = ("thresholds", "cases", "reasons")


def upgrade() -> None:
    for name in _TEXT:
        op.add_column("eval_runs", sa.Column(name, sa.Text(), nullable=True))
    for name in _JSON:
        op.add_column(
            "eval_runs",
            sa.Column(name, postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        )
    op.add_column("eval_runs", sa.Column("accepted_by", sa.Text(), nullable=True))
    op.add_column("eval_runs", sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("uq_eval_runs_run_name", "eval_runs", ["run_name"], unique=True)
    op.add_column(
        "llm_calls", sa.Column("eval_run_id", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        "llm_calls_eval_run_id_fkey", "llm_calls", "eval_runs", ["eval_run_id"], ["id"]
    )
    op.create_index("ix_llm_calls_eval_run_id", "llm_calls", ["eval_run_id"])


def downgrade() -> None:
    op.drop_index("ix_llm_calls_eval_run_id", table_name="llm_calls")
    op.drop_constraint("llm_calls_eval_run_id_fkey", "llm_calls", type_="foreignkey")
    op.drop_column("llm_calls", "eval_run_id")
    op.drop_index("uq_eval_runs_run_name", table_name="eval_runs")
    op.drop_column("eval_runs", "accepted_at")
    op.drop_column("eval_runs", "accepted_by")
    for name in (*reversed(_JSON), *reversed(_TEXT)):
        op.drop_column("eval_runs", name)
