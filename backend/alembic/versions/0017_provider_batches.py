"""Обычные фоновые запросы вместо пакетного API других провайдеров.

Revision ID: 0017
Revises: 0016
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "provider_batches",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("eval_run_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "state", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("id", name="pk_provider_batches"),
        sa.ForeignKeyConstraint(
            ["eval_run_id"],
            ["eval_runs.id"],
            name="fk_provider_batches_eval_run_id_eval_runs",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_provider_batches_eval_run_id", "provider_batches", ["eval_run_id"])


def downgrade() -> None:
    op.drop_table("provider_batches")
