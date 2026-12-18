"""продажи: задачи и планы менеджеров

Revision ID: 0121
Revises: 0120
Create Date: 2026-12-18

Spec 0098 §8 (issue #1514):

- `sales_tasks` — «Мои дела»: ручные задачи сотрудника и задачи правил отдела (первый ответ,
  «Без ответственного» дольше нормы, клиент молчит, срок предложения истёк, договор клиента
  кончается, «Закрыть расчёт», поступление). У задачи правила — `rule_key`, UNIQUE в отеле:
  повтор прохода воркера или события второй задачи не ставит (P-8).
- `sales_targets` — план менеджера на месяц отдела; только вставка, в силе последняя строка.

Обе таблицы тенантные, RLS по канону 0002. Новые таблицы, старый образ их не видит — шаг
обратно-совместим; downgrade удаляет таблицы вместе с политиками и индексами.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.schema import SchemaItem

revision = "0121"
down_revision = "0120"
branch_labels = None
depends_on = None

_TASKS = "sales_tasks"
_TARGETS = "sales_targets"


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


def _utc(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _tenant(table: str) -> list[SchemaItem]:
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


def _parent(table: str, column: str, parent: str) -> list[SchemaItem]:
    """Ссылка на строку раздела с каскадом: задача живёт, пока жив запрос или клиент."""
    return [
        sa.Column(column, sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            [column],
            [f"{parent}.id"],
            name=op.f(f"fk_{table}_{column}_{parent}"),
            ondelete="CASCADE",
        ),
    ]


def _user(table: str, column: str, *, nullable: bool = True) -> list[SchemaItem]:
    return [
        sa.Column(column, sa.Uuid(), nullable=nullable),
        sa.ForeignKeyConstraint([column], ["users.id"], name=op.f(f"fk_{table}_{column}_users")),
    ]


def _department(*, nullable: bool) -> sa.Column[object]:
    return sa.Column(
        "department",
        sa.Enum("rooms", "events", name="sales_department", native_enum=False, length=16),
        nullable=nullable,
    )


def _indexes(table: str, *columns: str) -> None:
    for column in ("tenant_id", *columns):
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column])
    _apply_tenant_rls(table)


def upgrade() -> None:
    rules = (
        "manual",
        "first_reply",
        "unassigned",
        "client_silent",
        "quote_expired",
        "agreement_ending",
        "close_settlement",
        "receipt",
    )
    op.create_table(
        _TASKS,
        *_tenant(_TASKS),
        sa.Column(
            "rule",
            sa.Enum(*rules, name="sales_task_rule", native_enum=False, length=16),
            nullable=False,
        ),
        sa.Column("rule_key", sa.String(length=80), nullable=True),
        _department(nullable=True),
        *_parent(_TASKS, "inquiry_id", "sales_inquiries"),
        *_parent(_TASKS, "client_id", "sales_clients"),
        *_user(_TASKS, "assignee_user_id"),
        sa.Column("text", sa.String(length=500), nullable=True),
        _utc("due_at"),
        _utc("created_at"),
        *_user(_TASKS, "created_by_user_id"),
        *_user(_TASKS, "on_behalf_of_user_id"),
        _utc("done_at", nullable=True),
        *_user(_TASKS, "done_by_user_id"),
        _utc("pushed_at", nullable=True),
        sa.UniqueConstraint("tenant_id", "rule_key", name="uq_sales_tasks_rule_key"),
        sa.CheckConstraint(
            "(rule = 'manual') = (rule_key IS NULL)",
            name=op.f(f"ck_{_TASKS}_manual_has_no_rule_key"),
        ),
        sa.CheckConstraint(
            "rule <> 'manual' OR text IS NOT NULL", name=op.f(f"ck_{_TASKS}_manual_has_text")
        ),
    )
    _indexes(_TASKS, "inquiry_id", "client_id", "assignee_user_id")
    op.create_table(
        _TARGETS,
        *_tenant(_TARGETS),
        *_user(_TARGETS, "user_id", nullable=False),
        _department(nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        _utc("created_at"),
        *_user(_TARGETS, "created_by_user_id", nullable=False),
        *_user(_TARGETS, "on_behalf_of_user_id"),
        sa.CheckConstraint("amount >= 0", name=op.f(f"ck_{_TARGETS}_amount_not_negative")),
        sa.CheckConstraint(
            "EXTRACT(DAY FROM month) = 1", name=op.f(f"ck_{_TARGETS}_month_first_day")
        ),
    )
    _indexes(_TARGETS, "user_id")


def downgrade() -> None:
    # Политики и индексы удаляются вместе с таблицами.
    op.drop_table(_TARGETS)
    op.drop_table(_TASKS)
