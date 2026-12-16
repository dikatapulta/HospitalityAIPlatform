"""учёт подписки отеля: тариф, ведомость за месяц, отметки оператора

Revision ID: 0103
Revises: 0101
Create Date: 2026-12-16

Spec 0097 §2.2–2.4 (issue #1195, ADR-029):

- `billing_plans` — тариф отеля с первого числа месяца: валюта, номерной фонд и ставка,
  включённый расход на модель и цена за $1 сверх, необязательная плата за проживания;
- `billing_statements` — ведомость за месяц, одна строка на редакцию: снимки счётчиков и
  тарифа (JSONB), строки, итог; UNIQUE `(tenant_id, month, revision)`;
- `billing_statement_marks` — отметки «выставлен» / «оплачен» на редакции; UNIQUE
  `(statement_id, kind)`.

RLS по канону 0002. Финансовые записи неизменяемы (план, Phase 3): право UPDATE у роли
приложения на три таблицы отозвано — правку отвергает база, а не только код. Право DELETE
остаётся: отель удаляется целиком (каскад от `tenants`, оффбординг #1191), и его требует
проверка изоляции (`tests/test_property_tenant_isolation.py`). Новые таблицы, старый образ их
не читает — шаг обратно-совместим. Downgrade удаляет таблицы вместе с ведомостями.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0103"
down_revision = "0101"
branch_labels = None
depends_on = None

_PLANS = "billing_plans"
_STATEMENTS = "billing_statements"
_MARKS = "billing_statement_marks"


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


def _money(name: str) -> sa.Column[object]:
    return sa.Column(name, sa.Numeric(precision=14, scale=2), nullable=False)


def upgrade() -> None:
    op.create_table(
        _PLANS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("room_count", sa.Integer(), nullable=False),
        _money("price_per_room"),
        sa.Column("included_llm_usd", sa.Numeric(precision=12, scale=2), nullable=False),
        _money("price_per_extra_llm_usd"),
        sa.Column("included_stays", sa.Integer(), nullable=False),
        _money("price_per_stay"),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_fk(_PLANS),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_billing_plans")),
    )
    op.create_index(op.f("ix_billing_plans_tenant_id"), _PLANS, ["tenant_id"])
    op.create_index("ix_billing_plans_tenant_id_starts_on", _PLANS, ["tenant_id", "starts_on"])

    op.create_table(
        _STATEMENTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("revision", sa.SmallInteger(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("usage", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("tariff", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("lines", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        _money("total"),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("composed_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_fk(_STATEMENTS),
        # Без каскада: тариф, на который опирается ведомость, не исчезает молча.
        sa.ForeignKeyConstraint(
            ["plan_id"], [f"{_PLANS}.id"], name=op.f("fk_billing_statements_plan_id_billing_plans")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_billing_statements")),
        sa.UniqueConstraint(
            "tenant_id", "month", "revision", name="uq_billing_statements_tenant_id_month_revision"
        ),
    )
    op.create_index(op.f("ix_billing_statements_tenant_id"), _STATEMENTS, ["tenant_id"])
    op.create_index(op.f("ix_billing_statements_plan_id"), _STATEMENTS, ["plan_id"])

    op.create_table(
        _MARKS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("statement_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column("marked_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_fk(_MARKS),
        sa.ForeignKeyConstraint(
            ["statement_id"],
            [f"{_STATEMENTS}.id"],
            name=op.f("fk_billing_statement_marks_statement_id_billing_statements"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_billing_statement_marks")),
        sa.UniqueConstraint(
            "statement_id", "kind", name="uq_billing_statement_marks_statement_id_kind"
        ),
    )
    op.create_index(op.f("ix_billing_statement_marks_tenant_id"), _MARKS, ["tenant_id"])
    op.create_index(op.f("ix_billing_statement_marks_statement_id"), _MARKS, ["statement_id"])

    for table_name in (_PLANS, _STATEMENTS, _MARKS):
        _apply_tenant_rls(table_name)
        op.execute(f"REVOKE UPDATE ON {table_name} FROM hospitality_app")


def downgrade() -> None:
    op.drop_table(_MARKS)
    op.drop_table(_STATEMENTS)
    op.drop_table(_PLANS)
