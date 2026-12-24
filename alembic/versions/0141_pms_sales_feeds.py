"""Opera для продаж: наличие по категориям и блоки групп, сторож их молчания

Revision ID: 0141
Revises: 0140
Create Date: 2026-12-24

Spec 0100 §2 (issue #1522, первый PR): два новых отчёта планировщика Opera тем же маршрутом
загрузки и тем же токеном отеля (ADR-004).

- `pms_sales_feeds` — таблица адаптера `opera_report`: последний принятый файл каждого вида
  (`report`: `availability_by_type` | `blocks`) — `source_id`, `taken_at`, отпечаток файла
  и строки массивом JSONB; файл заменяется целиком, на диск не ложится. Имён, броней и гостей
  в строках нет: ночь, категория и числа; у блока — код, даты, состояние, срок снятия.
- `sales_pms_report_state` — таблица модуля `sales`: когда команде ушёл алерт «отчёт Opera
  молчит» (ERR-SALES-080), один на эпизод.

Обе тенантные, RLS по канону 0002. Новые таблицы старому образу не видны — шаг
обратно-совместим; downgrade удаляет их вместе с политиками: первый же файл после подъёма
вернёт данные.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0141"
down_revision = "0140"
branch_labels = None
depends_on = None

_FEEDS = "pms_sales_feeds"
_STATE = "sales_pms_report_state"
_REPORTS = "report IN ('availability_by_type', 'blocks')"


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


def _tenant_fk(table_name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id"],
        ["tenants.id"],
        name=op.f(f"fk_{table_name}_tenant_id_tenants"),
        ondelete="CASCADE",
    )


def upgrade() -> None:
    op.create_table(
        _FEEDS,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("report", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("rows", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(_REPORTS, name=op.f(f"ck_{_FEEDS}_report_known")),
        _tenant_fk(_FEEDS),
        sa.PrimaryKeyConstraint("tenant_id", "report", name=op.f(f"pk_{_FEEDS}")),
    )
    _apply_tenant_rls(_FEEDS)
    op.create_table(
        _STATE,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("report", sa.String(length=32), nullable=False),
        sa.Column("silence_alerted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_REPORTS, name=op.f(f"ck_{_STATE}_report_known")),
        _tenant_fk(_STATE),
        sa.PrimaryKeyConstraint("tenant_id", "report", name=op.f(f"pk_{_STATE}")),
    )
    _apply_tenant_rls(_STATE)


def downgrade() -> None:
    # Политики и ограничения удаляются вместе с таблицами.
    op.drop_table(_STATE)
    op.drop_table(_FEEDS)
