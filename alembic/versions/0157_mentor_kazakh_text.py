"""mentor: казахский текст статьи кодекса и отметки «Перевод проверен»

Revision ID: 0157
Revises: 0155
Create Date: 2026-12-25

Spec 0116 §3–4 и §9 (issue #1619), PR 1:

- `mentor_codex_articles.title_kk`, `body_kk`, `source_kk` — казахский текст статьи из блока
  «##### Қазақша.» кодекса; NULL — блока нет. Строки индекса пересобирает каждая загрузка
  кодекса, поэтому бэкфилла нет: у прежних статей блока не было, NULL верен.
- `mentor_translation_checks` — отметка «Перевод проверен»: отпечаток пары текстов (SHA-256),
  дата и должность проверившего с подписанного листа, кто отметил. Номера статьи в строке нет:
  отметка держится за текст, перенумерация её не снимает, правка любого из двух текстов — снимает.

Тенантная по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права роли
приложения — через ALTER DEFAULT PRIVILEGES миграции 0002. Схема обратно-совместима: новые
колонки с NULL и новая таблица, которых старый образ не читает. Downgrade удаляет таблицу
и колонки: отметки проверки пропадут, лист придётся отмечать заново.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0157"
down_revision = "0155"
branch_labels = None
depends_on = None

_ARTICLES = "mentor_codex_articles"
_CHECKS = "mentor_translation_checks"
_KK_COLUMNS = ("title_kk", "body_kk", "source_kk")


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
    for column in _KK_COLUMNS:
        op.add_column(_ARTICLES, sa.Column(column, sa.Text(), nullable=True))
    op.create_table(
        _CHECKS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("pair_digest", sa.String(length=64), nullable=False),
        sa.Column("checked_on", sa.Date(), nullable=False),
        sa.Column("checker_title", sa.String(length=80), nullable=False),
        sa.Column("marked_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_CHECKS}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["marked_by_user_id"],
            ["users.id"],
            name=op.f(f"fk_{_CHECKS}_marked_by_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_CHECKS}")),
        sa.UniqueConstraint(
            "tenant_id", "pair_digest", name="uq_mentor_translation_checks_tenant_id_pair_digest"
        ),
    )
    op.create_index(op.f(f"ix_{_CHECKS}_tenant_id"), _CHECKS, ["tenant_id"])
    _apply_tenant_rls(_CHECKS)


def downgrade() -> None:
    # Политика и индекс удаляются вместе с таблицей.
    op.drop_table(_CHECKS)
    for column in reversed(_KK_COLUMNS):
        op.drop_column(_ARTICLES, column)
