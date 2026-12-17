"""табель: журнал исправлений дня, журнал месяцев, пометка «исправлено» у дня

Revision ID: 0110
Revises: 0109
Create Date: 2026-12-17

Spec 0096 §4, §6 (issue #1477, вкладка месяца):

- `timesheet_corrections` — исправления дня, только вставка: работник, даты, вид, значения
  (JSONB), причина, комментарий шифртекстом, кто и когда.
- `timesheet_periods` — журнал месяца, только вставка: закрыт с подтверждением (шифртекст
  доказательства) или открыт заново с причиной (шифртекст); состояние — последняя строка.
- `timesheet_days.corrected` — у дня есть действующее исправление; `server_default false`
  остаётся навсегда: старый образ вставляет дни без колонки.

RLS новых таблиц — по канону 0002. Схема обратно-совместима: старый образ новых таблиц
не видит, колонку дня заполняет умолчание. Бэкфилла нет — исправлений до миграции не было.
Downgrade удаляет таблицы и колонку: исправления и закрытия месяцев теряются, дни
пересчитываются старым кодом из отметок.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import SchemaItem

revision = "0110"
down_revision = "0109"
branch_labels = None
depends_on = None

_CORRECTIONS = "timesheet_corrections"
_PERIODS = "timesheet_periods"
_DAYS = "timesheet_days"
_EMPLOYEES = "timesheet_employees"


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


def _tenant_row(table: str) -> list[SchemaItem]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{table}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
    ]


def _user_fk(table: str, column: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], ["users.id"], name=op.f(f"fk_{table}_{column}_users"), ondelete="SET NULL"
    )


def upgrade() -> None:
    op.create_table(
        _CORRECTIONS,
        *_tenant_row(_CORRECTIONS),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("date_from", sa.Date(), nullable=False),
        sa.Column("date_to", sa.Date(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("values", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reason", sa.String(length=120), nullable=False),
        sa.Column("comment_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("created_by_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            [f"{_EMPLOYEES}.id"],
            name=op.f(f"fk_{_CORRECTIONS}_employee_id_{_EMPLOYEES}"),
            ondelete="CASCADE",
        ),
        _user_fk(_CORRECTIONS, "created_by_id"),
    )
    op.create_index(op.f(f"ix_{_CORRECTIONS}_tenant_id"), _CORRECTIONS, ["tenant_id"])
    op.create_index(op.f(f"ix_{_CORRECTIONS}_employee_id"), _CORRECTIONS, ["employee_id"])
    op.create_index(
        "ix_timesheet_corrections_employee_dates",
        _CORRECTIONS,
        ["tenant_id", "employee_id", "date_from"],
    )
    _apply_tenant_rls(_CORRECTIONS)

    op.create_table(
        _PERIODS,
        *_tenant_row(_PERIODS),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=8), nullable=False),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("reason_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _user_fk(_PERIODS, "actor_user_id"),
    )
    op.create_index(op.f(f"ix_{_PERIODS}_tenant_id"), _PERIODS, ["tenant_id"])
    op.create_index("ix_timesheet_periods_month", _PERIODS, ["tenant_id", "month", "created_at"])
    _apply_tenant_rls(_PERIODS)

    op.add_column(
        _DAYS,
        sa.Column("corrected", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column(_DAYS, "corrected")
    op.drop_index("ix_timesheet_periods_month", table_name=_PERIODS)
    op.drop_index(op.f(f"ix_{_PERIODS}_tenant_id"), table_name=_PERIODS)
    op.drop_table(_PERIODS)
    op.drop_index("ix_timesheet_corrections_employee_dates", table_name=_CORRECTIONS)
    op.drop_index(op.f(f"ix_{_CORRECTIONS}_employee_id"), table_name=_CORRECTIONS)
    op.drop_index(op.f(f"ix_{_CORRECTIONS}_tenant_id"), table_name=_CORRECTIONS)
    op.drop_table(_CORRECTIONS)
