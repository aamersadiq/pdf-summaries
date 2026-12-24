"""Langfuse trace and observation ids on llm_calls

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("llm_calls", sa.Column("langfuse_trace_id", sa.Text(), nullable=True))
    op.add_column("llm_calls", sa.Column("langfuse_observation_id", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("llm_calls", "langfuse_observation_id")
    op.drop_column("llm_calls", "langfuse_trace_id")
