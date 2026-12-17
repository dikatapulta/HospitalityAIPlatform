"""табель: причины расхождения итогов ручного табеля

Revision ID: 0109
Revises: 0108
Create Date: 2026-12-17

Spec 0096 §8 (issue #1479, вкладка «Сверка»): `timesheet_totals_reasons` — причина, которую
ведущий табель выбрал для расхождения итогов ручного табеля с табелем по отметкам; ключ —
период и табельный номер, UNIQUE. Файл итогов не хранится.

RLS — по канону 0002. Схема обратно-совместима: старый образ новой таблицы не видит.
Бэкфилла нет. Downgrade удаляет таблицу: выбранные причины теряются, табель остаётся.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0109"
down_revision = "0108"
branch_labels = None
depends_on = None

_TABLE = "timesheet_totals_reasons"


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
        sa.Column("date_from", sa.Date(), nullable=False),
        sa.Column("date_to", sa.Date(), nullable=False),
        sa.Column("personnel_number", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=16), nullable=False),
        sa.Column("decided_by_id", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_TABLE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by_id"],
            ["users.id"],
            name=op.f(f"fk_{_TABLE}_decided_by_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE}")),
        sa.UniqueConstraint(
            "tenant_id",
            "date_from",
            "date_to",
            "personnel_number",
            name="uq_timesheet_totals_reasons_period_number",
        ),
    )
    op.create_index(op.f(f"ix_{_TABLE}_tenant_id"), _TABLE, ["tenant_id"])
    _apply_tenant_rls(_TABLE)


def downgrade() -> None:
    op.drop_index(op.f(f"ix_{_TABLE}_tenant_id"), table_name=_TABLE)
    op.drop_table(_TABLE)
