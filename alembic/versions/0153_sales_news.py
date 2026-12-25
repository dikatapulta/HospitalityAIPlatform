"""sales: новости города — новости лент с оценкой модели и состояние чтения лент

Revision ID: 0153
Revises: 0151
Create Date: 2026-12-25

Spec 0100 §7 (issue #1524), модуль `sales`:

- `sales_news_items` — новость ленты: заголовок, ссылка, источник, дата, аннотация; оценка
  модели (`useful`, отдел, «почему», «что можно сделать»), отметки менеджера («Отметить
  полезной», «Скрыть») и запрос, созданный из новости. Уникальна по отпечатку ссылки:
  сама ссылка бывает длиннее предела строки индекса;
- `sales_news_feeds` — курсор ленты и с какого времени она не читается.

Обе тенантные, RLS по канону 0002. Новых таблиц старый образ не видит — шаг обратно-совместим.
Downgrade удаляет таблицы: новости придут из лент снова, отметки менеджеров пропадут.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0153"
down_revision = "0151"
branch_labels = None
depends_on = None

_ITEMS = "sales_news_items"
_FEEDS = "sales_news_feeds"
_DEPARTMENT = sa.Enum("rooms", "events", name="sales_department", native_enum=False, length=16)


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


def _user_fk(column: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint([column], ["users.id"], name=op.f(f"fk_{_ITEMS}_{column}_users"))


def upgrade() -> None:
    op.create_table(
        _ITEMS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=2048), nullable=False),
        sa.Column("link", sa.String(length=2048), nullable=False),
        sa.Column("link_digest", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("summary", sa.String(length=1000), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rating_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rating_deferred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("useful", sa.Boolean(), nullable=True),
        sa.Column("department", _DEPARTMENT, nullable=True),
        sa.Column("why", sa.String(length=300), nullable=True),
        sa.Column("action", sa.String(length=300), nullable=True),
        sa.Column("marked_useful_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("marked_useful_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("hidden_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("inquiry_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint(
            "(rated_at IS NULL) = (useful IS NULL)", name=op.f(f"ck_{_ITEMS}_rated_has_verdict")
        ),
        _tenant_fk(_ITEMS),
        _user_fk("marked_useful_by_user_id"),
        _user_fk("hidden_by_user_id"),
        sa.ForeignKeyConstraint(
            ["inquiry_id"],
            ["sales_inquiries.id"],
            name=op.f(f"fk_{_ITEMS}_inquiry_id_sales_inquiries"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_ITEMS}")),
        sa.UniqueConstraint("tenant_id", "link_digest", name="uq_sales_news_items_link"),
    )
    for column in ("tenant_id", "created_at", "inquiry_id"):
        op.create_index(op.f(f"ix_{_ITEMS}_{column}"), _ITEMS, [column])
    _apply_tenant_rls(_ITEMS)
    op.create_table(
        _FEEDS,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("source_digest", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=2048), nullable=False),
        sa.Column("cursor", sa.String(length=1024), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("failed_since", sa.DateTime(timezone=True), nullable=True),
        _tenant_fk(_FEEDS),
        sa.PrimaryKeyConstraint("tenant_id", "source_digest", name=op.f(f"pk_{_FEEDS}")),
    )
    _apply_tenant_rls(_FEEDS)


def downgrade() -> None:
    # Политики, индексы и ограничения удаляются вместе с таблицами.
    op.drop_table(_FEEDS)
    op.drop_table(_ITEMS)
