"""mentor: вопросы «Спросить» без статьи — mentor_unanswered

Revision ID: 0127
Revises: 0123
Create Date: 2026-12-23

Spec 0110 §3.3 п. 3 и §4 (issue #1613): вопрос «Наставнику», на который в кодексе не
нашлось статьи, пишется строкой без имени и без `user_id`; по этому списку менеджер
отеля дописывает кодекс. Вопрос — текст сотрудника (PII_REGISTRY), живёт столько же,
сколько реплики «Наставника», и удаляется ретеншном. Канон — таблица
`staff_help_unanswered` (миграция 0092).

Тенантная по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права
роли приложения — через ALTER DEFAULT PRIVILEGES миграции 0002.

Схема обратно-совместима: новая таблица, которую старый образ не читает. Бэкфилла нет —
вопросов до этой миграции не было. Downgrade удаляет таблицу: теряются только вопросы,
по которым кодекс ещё не дописали.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0127"
down_revision = "0123"
branch_labels = None
depends_on = None

_TABLE = "mentor_unanswered"


def _apply_tenant_rls(table_name: str) -> None:
    """КАНОН (копия из миграции 0002 — см. обоснование в её докстринге)."""
    op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY tenant_isolation ON {table_name}
        USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)
        WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)
        """
    )


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("question", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_TABLE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE}")),
    )
    op.create_index(op.f(f"ix_{_TABLE}_tenant_id"), _TABLE, ["tenant_id"])
    op.create_index(op.f(f"ix_{_TABLE}_created_at"), _TABLE, ["created_at"])
    _apply_tenant_rls(_TABLE)


def downgrade() -> None:
    # Политика и индексы удаляются вместе с таблицей.
    op.drop_table(_TABLE)
