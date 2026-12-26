"""mentor: язык занятия — выбор сотрудника, язык вопроса, отметки и показа

Revision ID: 0159
Revises: 0158
Create Date: 2026-12-26

Spec 0116 §5–6 и §9 (issue #1619), PR 2:

- `mentor_learner_settings` — язык занятия, который сотрудник выбрал сам; строки нет — русский.
- `mentor_conversations.quiz_language` — на каком языке задан открытый вопрос; NULL — вопроса нет
  или его задал образ до этой миграции, то есть по-русски.
- `mentor_article_flags.language` — под каким текстом нажали «Неточность в статье».
- `mentor_lesson_items.language` — на каком языке статью показали в уроке последний раз;
  `article_digest` той же строки у казахского показа — отпечаток пары текстов.

Поимённые данные работника (PII_REGISTRY): строка `users` удалена — выбор уходит с ней (FK CASCADE).
Тенантная по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права роли приложения —
через ALTER DEFAULT PRIVILEGES миграции 0002.

Схема обратно-совместима: новая таблица и колонки с NULL или `server_default 'ru'` — старый образ
их не читает и не пишет, а его строки и правда русские, поэтому бэкфилла нет. Downgrade удаляет
таблицу и колонки: выбор языка пропадёт, занятия пойдут по-русски.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0159"
down_revision = "0158"
branch_labels = None
depends_on = None

_SETTINGS = "mentor_learner_settings"
_CONVERSATIONS = "mentor_conversations"
_WITH_LANGUAGE = ("mentor_article_flags", "mentor_lesson_items")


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
        _SETTINGS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("language", sa.String(length=16), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_SETTINGS}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f(f"fk_{_SETTINGS}_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_SETTINGS}")),
        sa.UniqueConstraint(
            "tenant_id", "user_id", name="uq_mentor_learner_settings_tenant_id_user_id"
        ),
    )
    op.create_index(op.f(f"ix_{_SETTINGS}_tenant_id"), _SETTINGS, ["tenant_id"])
    op.create_index(op.f(f"ix_{_SETTINGS}_user_id"), _SETTINGS, ["user_id"])
    _apply_tenant_rls(_SETTINGS)
    op.add_column(_CONVERSATIONS, sa.Column("quiz_language", sa.String(length=16), nullable=True))
    for table in _WITH_LANGUAGE:
        op.add_column(
            table,
            sa.Column("language", sa.String(length=16), server_default="ru", nullable=False),
        )


def downgrade() -> None:
    for table in reversed(_WITH_LANGUAGE):
        op.drop_column(table, "language")
    op.drop_column(_CONVERSATIONS, "quiz_language")
    # Политика и индексы удаляются вместе с таблицей.
    op.drop_table(_SETTINGS)
