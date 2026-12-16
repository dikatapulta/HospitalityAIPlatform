"""platform: «Сообщить о проблеме» — staff_problem_reports

Revision ID: 0101
Revises: 0100
Create Date: 2026-12-16

Spec 0097 (issue #1055): сотрудник пишет о сбое кабинета формой из подвала страницы; строка —
текст, шаблон страницы и время, без имени и без `user_id`. Читает только суперадмин. Текст —
слова сотрудника (PII_REGISTRY), живёт 90 дней от записи и удаляется ретеншном.

Тенантная по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права
роли приложения — через ALTER DEFAULT PRIVILEGES миграции 0002.

Схема обратно-совместима: новая таблица, которую старый образ не читает. Бэкфилла нет —
сообщений до этой миграции не было. Downgrade удаляет таблицу: теряются только
неразобранные сообщения.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None

_TABLE = "staff_problem_reports"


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
        sa.Column("text", sa.String(length=1000), nullable=False),
        sa.Column("page", sa.String(length=60), nullable=False),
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
