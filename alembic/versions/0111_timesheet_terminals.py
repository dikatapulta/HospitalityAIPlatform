"""табель: состояние терминалов отеля и сброс курсора источника

Revision ID: 0111
Revises: 0110
Create Date: 2026-12-17

Spec 0096 §8 (issue #1481, наблюдение):

- `timesheet_terminals` — строка на терминал: что адаптер сказал при последнем опросе, когда
  терминал последний раз отвечал и какие эпизоды наблюдения идут («молчит», «журнал очищен»,
  «часы расходятся»). Пишет воркер, кабинет читает для плашек.
- `timesheet_sync_state.log_reset_at` — когда источник не признал курсор и журнал стал
  читаться с начала (журнал терминала очищен): плашка ведущему табель.

RLS новой таблицы — по канону 0002. Схема обратно-совместима: старый образ новой таблицы не
видит, колонка допускает NULL. Бэкфилла нет. Downgrade удаляет таблицу и колонку: состояние
терминалов воркер соберёт заново первым же проходом, идущие эпизоды забываются.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0111"
down_revision = "0110"
branch_labels = None
depends_on = None

_TABLE = "timesheet_terminals"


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
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("terminal_key", sa.String(length=32), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("responding", sa.Boolean(), nullable=False),
        sa.Column("failure", sa.String(length=16), nullable=True),
        sa.Column("clock_drift_seconds", sa.Integer(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("silent_alerted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("log_cleared_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("drift_alerted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_TABLE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("tenant_id", "terminal_key", name=op.f(f"pk_{_TABLE}")),
    )
    _apply_tenant_rls(_TABLE)
    op.add_column(
        "timesheet_sync_state",
        sa.Column("log_reset_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("timesheet_sync_state", "log_reset_at")
    op.drop_table(_TABLE)
