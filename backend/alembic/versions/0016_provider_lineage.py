"""Провайдер анализа и вызова; идентификаторы моделей с пространством имен.

Revision ID: 0016
Revises: 0015
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MODELS = (
    ("agent_runs", "model"),
    ("model_prices", "model"),
    ("match_assessments", "model"),
    ("predictions", "llm_model"),
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in ("analyses", "agent_runs"):
        op.add_column(
            table, sa.Column("provider", sa.String(16), nullable=False, server_default="anthropic")
        )
    for table, column in _MODELS:
        op.alter_column(table, column, type_=sa.String(160), existing_type=sa.String(64))


def downgrade() -> None:
    # Старое приложение не умеет новые пространства имен. Не обрезаем идентификаторы
    # и не уничтожаем историю: оператор сначала должен удалить или перенести новые данные.
    bind = op.get_bind()
    for table in ("analyses", "agent_runs"):
        if bind.scalar(
            sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE provider <> 'anthropic')")
        ):
            raise RuntimeError("provider history must be migrated before downgrading")
    for table, column in _MODELS:
        present = bind.scalar(
            sa.text(
                f"SELECT EXISTS (SELECT 1 FROM {table} "
                f"WHERE length({column}) > 64 OR {column} LIKE '%:%')"
            )
        )
        if present:
            raise RuntimeError("provider model identifiers do not fit the previous schema")
    for table, column in reversed(_MODELS):
        op.alter_column(table, column, type_=sa.String(64), existing_type=sa.String(160))
    for table in ("agent_runs", "analyses"):
        op.drop_column(table, "provider")
