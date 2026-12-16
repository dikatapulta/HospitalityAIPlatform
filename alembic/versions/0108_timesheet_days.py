"""табель: графики, назначения графика с даты, дни табеля

Revision ID: 0108
Revises: 0106
Create Date: 2026-12-16

Spec 0096 §4–§5 (issue #1476, графики и расчёт дня модуля `timesheet`):

- `timesheet_schedules` — график: вид (`weekly` | `cycle`), учёт (`daily` | `summarized`),
  учётный период в месяцах, смены массивом JSONB, праздник — выходной ли.
- `timesheet_schedule_assignments` — график работнику с даты; UNIQUE «работник, дата».
- `timesheet_days` — день табеля `(работник, дата)`: приход, уход, минуты, отклонения;
  UNIQUE «работник, дата».

RLS новых таблиц — по канону 0002. Схема обратно-совместима: старый образ новых таблиц не
видит. Бэкфилла нет — дни считает код после миграции (проход синхронизации и пересчёт).
Downgrade удаляет таблицы: графики и посчитанные дни теряются, отметки остаются.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import SchemaItem

revision = "0108"
down_revision = "0106"
branch_labels = None
depends_on = None

_SCHEDULES = "timesheet_schedules"
_ASSIGNMENTS = "timesheet_schedule_assignments"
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


def _employee_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["employee_id"],
        [f"{_EMPLOYEES}.id"],
        name=op.f(f"fk_{table}_employee_id_{_EMPLOYEES}"),
        ondelete="CASCADE",
    )


def _schedule_fk(table: str, ondelete: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["schedule_id"],
        [f"{_SCHEDULES}.id"],
        name=op.f(f"fk_{table}_schedule_id_{_SCHEDULES}"),
        ondelete=ondelete,
    )


def upgrade() -> None:
    op.create_table(
        _SCHEDULES,
        *_tenant_row(_SCHEDULES),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("accounting", sa.String(length=12), nullable=False),
        sa.Column("period_months", sa.SmallInteger(), nullable=False),
        sa.Column("days", postgresql.JSONB(), nullable=False),
        sa.Column("holidays_off", sa.Boolean(), nullable=False),
        sa.Column("created_by_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _user_fk(_SCHEDULES, "created_by_id"),
    )
    op.create_index(op.f("ix_timesheet_schedules_tenant_id"), _SCHEDULES, ["tenant_id"])
    _apply_tenant_rls(_SCHEDULES)

    op.create_table(
        _ASSIGNMENTS,
        *_tenant_row(_ASSIGNMENTS),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("schedule_id", sa.Uuid(), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("cycle_start", sa.Date(), nullable=True),
        sa.Column("assigned_by_id", sa.Uuid(), nullable=True),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=False),
        _employee_fk(_ASSIGNMENTS),
        _schedule_fk(_ASSIGNMENTS, "RESTRICT"),
        _user_fk(_ASSIGNMENTS, "assigned_by_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "employee_id",
            "valid_from",
            name="uq_timesheet_schedule_assignments_employee_from",
        ),
    )
    for column in ("tenant_id", "employee_id", "schedule_id"):
        op.create_index(op.f(f"ix_timesheet_schedule_assignments_{column}"), _ASSIGNMENTS, [column])
    _apply_tenant_rls(_ASSIGNMENTS)

    op.create_table(
        _DAYS,
        *_tenant_row(_DAYS),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("work_date", sa.Date(), nullable=False),
        sa.Column("schedule_id", sa.Uuid(), nullable=True),
        sa.Column("shift_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("shift_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rest_day", sa.Boolean(), nullable=False),
        sa.Column("scheduled_minutes", sa.Integer(), nullable=False),
        sa.Column("first_in", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_out", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worked_minutes", sa.Integer(), nullable=False),
        sa.Column("night_minutes", sa.Integer(), nullable=False),
        sa.Column("holiday_minutes", sa.Integer(), nullable=False),
        sa.Column("over_schedule_minutes", sa.Integer(), nullable=False),
        sa.Column("overtime_minutes", sa.Integer(), nullable=False),
        sa.Column("absence_code", sa.String(length=4), nullable=True),
        sa.Column("needs_decision", sa.Boolean(), nullable=False),
        sa.Column("deviations", postgresql.JSONB(), nullable=False),
        sa.Column("calc_version", sa.SmallInteger(), nullable=False),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        _employee_fk(_DAYS),
        _schedule_fk(_DAYS, "SET NULL"),
        sa.UniqueConstraint(
            "tenant_id", "employee_id", "work_date", name="uq_timesheet_days_employee_date"
        ),
    )
    op.create_index(op.f("ix_timesheet_days_tenant_id"), _DAYS, ["tenant_id"])
    op.create_index(op.f("ix_timesheet_days_employee_id"), _DAYS, ["employee_id"])
    op.create_index("ix_timesheet_days_tenant_date", _DAYS, ["tenant_id", "work_date"])
    _apply_tenant_rls(_DAYS)


def downgrade() -> None:
    op.drop_table(_DAYS)
    op.drop_table(_ASSIGNMENTS)
    op.drop_table(_SCHEDULES)
