"""Отдельные подключения провайдеров ИИ (Р30), без переноса старых ключей Anthropic.

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-05

Старые зашифрованные ключи остаются на месте и используются, пока владелец не выбрал
новое подключение. Общий ключ один на провайдера, личный — один на участника и
провайдера. Частичные уникальные индексы исключают две активные записи одного владельца.
Удаление участника удаляет его подключения вместе с ключами через ON DELETE CASCADE.
Откат удаляет только новые подключения, старые ключи Anthropic не меняет.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "ai_connections",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("scope", sa.String(8), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("key_version", sa.Integer(), nullable=False),
        sa.Column("last4", sa.String(4), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "config", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("active", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "provider IN ('anthropic', 'openai', 'deepseek', 'kimi', 'qwen', 'gemini')",
            name=op.f("ck_ai_connections_provider"),
        ),
        sa.CheckConstraint(
            "(scope = 'admin' AND user_id IS NULL) OR (scope = 'own' AND user_id IS NOT NULL)",
            name=op.f("ck_ai_connections_scope_owner"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_ai_connections_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_connections")),
    )
    for name, columns, condition in (
        ("uq_ai_connections_admin_provider", ["provider"], "scope = 'admin'"),
        ("uq_ai_connections_own_provider", ["user_id", "provider"], "scope = 'own'"),
        ("uq_ai_connections_admin_active", ["scope"], "scope = 'admin' AND active"),
        ("uq_ai_connections_own_active", ["user_id"], "scope = 'own' AND active"),
    ):
        op.create_index(
            name, "ai_connections", columns, unique=True, postgresql_where=sa.text(condition)
        )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("ai_connections")
