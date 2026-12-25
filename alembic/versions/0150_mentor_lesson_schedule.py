"""mentor: расписание «Урока дня» — назначения, повторения и дни

Revision ID: 0150
Revises: 0147
Create Date: 2026-12-25

Spec 0114 §3–5 и §10 (issue #1617), PR 1:

- `mentor_lesson_assignments` — назначение урока: снимок глав `{number, title}` и ключи служб
  массивами, автор, когда снято. Копия `mentor_exam_assignments` (0067).
- `mentor_lesson_items` — повторение одной статьи одним сотрудником: номер и отпечаток статьи,
  шаг, верных подряд, день следующего показа (у ушедшей из урока статьи — пусто, CHECK).
- `mentor_lesson_days` — состав урока сотрудника на день с оценками; живёт 30 дней, удаляет
  проход ретеншна.

Поимённые данные о работе сотрудника (PII_REGISTRY): строка `users` удалена — повторения и дни
уходят с ней (FK CASCADE). Тенантные по канону 0002: RLS ENABLE + FORCE + политика
`tenant_isolation`; права роли приложения — через ALTER DEFAULT PRIVILEGES миграции 0002.

Схема обратно-совместима: новые таблицы, которых старый образ не читает. Бэкфилла нет — уроков
до этой миграции не было. Downgrade удаляет таблицы: расписание повторений начнётся заново.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0150"
down_revision = "0147"
branch_labels = None
depends_on = None

_ASSIGNMENTS = "mentor_lesson_assignments"
_ITEMS = "mentor_lesson_items"
_DAYS = "mentor_lesson_days"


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


def _foreign_key(table: str, column: str, target: str, ondelete: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column],
        [f"{target}.id"],
        name=op.f(f"fk_{table}_{column}_{target}"),
        ondelete=ondelete,
    )


def upgrade() -> None:
    op.create_table(
        _ASSIGNMENTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("chapters", postgresql.JSONB(), nullable=False),
        sa.Column("service_keys", postgresql.JSONB(), nullable=False),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        _foreign_key(_ASSIGNMENTS, "tenant_id", "tenants", "CASCADE"),
        _foreign_key(_ASSIGNMENTS, "created_by_user_id", "users", "SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_ASSIGNMENTS}")),
    )
    op.create_table(
        _ITEMS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("article_number", sa.String(length=16), nullable=False),
        sa.Column("article_digest", sa.String(length=64), nullable=False),
        sa.Column("step", sa.String(length=16), nullable=False),
        sa.Column("correct_streak", sa.Integer(), nullable=False),
        sa.Column("due_on", sa.Date(), nullable=True),
        sa.Column("last_grade", sa.String(length=16), nullable=True),
        sa.Column("last_shown_on", sa.Date(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(step = 'retired') = (due_on IS NULL)",
            name=op.f(f"ck_{_ITEMS}_only_retired_is_not_due"),
        ),
        _foreign_key(_ITEMS, "tenant_id", "tenants", "CASCADE"),
        _foreign_key(_ITEMS, "user_id", "users", "CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_ITEMS}")),
        sa.UniqueConstraint(
            "tenant_id",
            "user_id",
            "article_number",
            name="uq_mentor_lesson_items_tenant_id_user_id_article_number",
        ),
    )
    op.create_table(
        _DAYS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("lesson_on", sa.Date(), nullable=False),
        sa.Column("articles", postgresql.JSONB(), nullable=False),
        _foreign_key(_DAYS, "tenant_id", "tenants", "CASCADE"),
        _foreign_key(_DAYS, "user_id", "users", "CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_DAYS}")),
        sa.UniqueConstraint(
            "tenant_id",
            "user_id",
            "lesson_on",
            name="uq_mentor_lesson_days_tenant_id_user_id_lesson_on",
        ),
    )
    for table in (_ASSIGNMENTS, _ITEMS, _DAYS):
        op.create_index(op.f(f"ix_{table}_tenant_id"), table, ["tenant_id"])
        _apply_tenant_rls(table)
    for table in (_ITEMS, _DAYS):
        op.create_index(op.f(f"ix_{table}_user_id"), table, ["user_id"])


def downgrade() -> None:
    # Политики и индексы удаляются вместе с таблицами.
    op.drop_table(_DAYS)
    op.drop_table(_ITEMS)
    op.drop_table(_ASSIGNMENTS)
