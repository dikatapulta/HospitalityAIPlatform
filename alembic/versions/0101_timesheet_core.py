"""табель: работники, номера в терминале, отметки, состояние синхронизации, доступ на членстве

Revision ID: 0101
Revises: 0100
Create Date: 2026-12-16

Spec 0096 §4, §8 (issue #1475, ядро модуля `timesheet`):

- `timesheet_employees` — работник табеля: табельный номер (UNIQUE в отеле), ФИО, должность,
  подразделение, даты приёма и увольнения, необязательная учётка кабинета.
- `timesheet_clock_ids` — номер в терминале (UNIQUE в отеле) → работник; NULL — «не работник».
- `timesheet_punches` — отметки, только вставка: UNIQUE «отель, терминал, номер, время».
- `timesheet_sync_state` — курсор источника и время последней удачной синхронизации.
- `tenant_memberships.timesheet_access VARCHAR(16) NULL` — `keeper` | `viewer` | нет доступа.

RLS новых таблиц — по канону 0002; `tenant_memberships` — whitelist-исключение ADR-008 §6.
Схема обратно-совместима: старый образ новых таблиц не видит, колонка членства допускает NULL.
Бэкфилла нет — данных табеля до этой миграции не было. Downgrade удаляет таблицы и колонку:
отметки и работники теряются, табель старым образом не читается.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.schema import SchemaItem

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None

_EMPLOYEES = "timesheet_employees"
_CLOCK_IDS = "timesheet_clock_ids"
_PUNCHES = "timesheet_punches"
_SYNC_STATE = "timesheet_sync_state"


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
        _EMPLOYEES,
        *_tenant_row(_EMPLOYEES),
        sa.Column("personnel_number", sa.String(length=32), nullable=False),
        sa.Column("full_name", sa.String(length=255), nullable=False),
        sa.Column("position", sa.String(length=120), nullable=True),
        sa.Column("department", sa.String(length=120), nullable=True),
        sa.Column("hired_on", sa.Date(), nullable=True),
        sa.Column("dismissed_on", sa.Date(), nullable=True),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        _user_fk(_EMPLOYEES, "user_id"),
        sa.UniqueConstraint(
            "tenant_id", "personnel_number", name="uq_timesheet_employees_tenant_id_number"
        ),
    )
    op.create_index(op.f("ix_timesheet_employees_tenant_id"), _EMPLOYEES, ["tenant_id"])
    op.create_index(op.f("ix_timesheet_employees_user_id"), _EMPLOYEES, ["user_id"])
    _apply_tenant_rls(_EMPLOYEES)

    op.create_table(
        _CLOCK_IDS,
        *_tenant_row(_CLOCK_IDS),
        sa.Column("clock_user_id", sa.String(length=24), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=True),
        sa.Column("mapped_by_id", sa.Uuid(), nullable=True),
        sa.Column("mapped_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            [f"{_EMPLOYEES}.id"],
            name=op.f(f"fk_{_CLOCK_IDS}_employee_id_{_EMPLOYEES}"),
            ondelete="CASCADE",
        ),
        _user_fk(_CLOCK_IDS, "mapped_by_id"),
        sa.UniqueConstraint(
            "tenant_id", "clock_user_id", name="uq_timesheet_clock_ids_tenant_id_clock_user_id"
        ),
    )
    op.create_index(op.f("ix_timesheet_clock_ids_tenant_id"), _CLOCK_IDS, ["tenant_id"])
    op.create_index(op.f("ix_timesheet_clock_ids_employee_id"), _CLOCK_IDS, ["employee_id"])
    _apply_tenant_rls(_CLOCK_IDS)

    op.create_table(
        _PUNCHES,
        *_tenant_row(_PUNCHES),
        sa.Column("terminal_key", sa.String(length=32), nullable=False),
        sa.Column("clock_user_id", sa.String(length=24), nullable=False),
        sa.Column("punched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("source", sa.String(length=8), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "tenant_id",
            "terminal_key",
            "clock_user_id",
            "punched_at",
            name="uq_timesheet_punches_terminal_clock_time",
        ),
    )
    op.create_index(op.f("ix_timesheet_punches_tenant_id"), _PUNCHES, ["tenant_id"])
    op.create_index(
        "ix_timesheet_punches_tenant_clock_time",
        _PUNCHES,
        ["tenant_id", "clock_user_id", "punched_at"],
    )
    op.create_index("ix_timesheet_punches_tenant_time", _PUNCHES, ["tenant_id", "punched_at"])
    _apply_tenant_rls(_PUNCHES)

    op.create_table(
        _SYNC_STATE,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("cursor", sa.String(length=255), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_SYNC_STATE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f(f"pk_{_SYNC_STATE}")),
    )
    _apply_tenant_rls(_SYNC_STATE)

    op.add_column(
        "tenant_memberships", sa.Column("timesheet_access", sa.String(length=16), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("tenant_memberships", "timesheet_access")
    op.drop_table(_SYNC_STATE)
    op.drop_table(_PUNCHES)
    op.drop_table(_CLOCK_IDS)
    op.drop_table(_EMPLOYEES)
