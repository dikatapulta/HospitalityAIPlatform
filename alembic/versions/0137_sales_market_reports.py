"""продажи: отчёты о рынке

Revision ID: 0137
Revises: 0134
Create Date: 2026-12-23

Spec 0100 §8 (issue #1525): `sales_market_reports` — числа отеля и конкурентной группы за период
из файла, который загрузил руководитель отдела (загрузка, средняя цена ночи, доход на номер,
индексы). Файл не хранится; данных людей в строке нет. Тенантная таблица, RLS по канону 0002.
Новая таблица, старый образ её не видит — шаг обратно-совместим; downgrade удаляет её вместе
с политикой и индексами.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0137"
down_revision = "0134"
branch_labels = None
depends_on = None

_TABLE = "sales_market_reports"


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


def _numbers(precision: int, scale: int, *names: str) -> list[sa.Column[object]]:
    return [
        sa.Column(name, sa.Numeric(precision=precision, scale=scale), nullable=False)
        for name in names
    ]


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        *_numbers(5, 2, "hotel_occupancy"),
        *_numbers(12, 2, "hotel_adr", "hotel_revpar"),
        *_numbers(5, 2, "market_occupancy"),
        *_numbers(12, 2, "market_adr", "market_revpar"),
        *_numbers(16, 1, "occupancy_index", "adr_index", "revpar_index"),
        sa.Column("backend", sa.String(length=16), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("period_end >= period_start", name=op.f(f"ck_{_TABLE}_period_ordered")),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_TABLE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE}")),
    )
    for column in ("tenant_id", "period_end"):
        op.create_index(op.f(f"ix_{_TABLE}_{column}"), _TABLE, [column])
    _apply_tenant_rls(_TABLE)


def downgrade() -> None:
    # Политика и индексы удаляются вместе с таблицей.
    op.drop_table(_TABLE)
