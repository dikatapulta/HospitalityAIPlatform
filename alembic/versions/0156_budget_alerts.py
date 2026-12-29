"""budgets: предупреждения о порогах бюджета и отметка «контролёров позвали» у закупки

Revision ID: 0156
Revises: 0155
Create Date: 2026-12-25

Spec 0093 §5 (issue #1317, PR 4 серии), модуль `budgets`:

- `budget_alerts` — порог «израсходовано», пройденный подразделением впервые за период:
  UNIQUE `(department_id, period_start, threshold)` держит одно предупреждение на порог,
  `pushed_at` — рассылка позвала распорядителей и контролёров. RLS по канону 0002;
- `purchases.overrun_pushed_at TIMESTAMPTZ NULL` — о закупке сверх лимита контролёров позвали.

Обратно-совместим: старый образ таблицы не видит, колонка пуста по умолчанию. Downgrade стирает
отметки: после повторного обновления о порогах текущего периода позовут ещё раз.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0156"
down_revision = "0155"
branch_labels = None
depends_on = None

_TABLE = "budget_alerts"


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
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("threshold", sa.SmallInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pushed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_TABLE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name=op.f(f"fk_{_TABLE}_department_id_departments"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE}")),
        sa.UniqueConstraint(
            "department_id",
            "period_start",
            "threshold",
            name=op.f(f"uq_{_TABLE}_department_id"),
        ),
    )
    op.create_index(op.f(f"ix_{_TABLE}_tenant_id"), _TABLE, ["tenant_id"])
    _apply_tenant_rls(_TABLE)
    op.add_column(
        "purchases", sa.Column("overrun_pushed_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("purchases", "overrun_pushed_at")
    op.drop_table(_TABLE)
