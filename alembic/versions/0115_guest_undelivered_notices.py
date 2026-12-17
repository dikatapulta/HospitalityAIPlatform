"""channels: итог заявки, не ушедший гостю, — guest_undelivered_notices

Revision ID: 0115
Revises: 0114
Create Date: 2026-12-17

Spec 0102 §4.2 (issue #1571): итог заявки или поправка о возврате в работу не ушли гостю
в WhatsApp (гость молчит дольше суток, а шаблона нет, или Meta отказала). У отеля без чатов
служб в Telegram о таком знал только журнал — теперь доставка пишет строку, а кабинет
показывает её плашкой, пока сотрудник не нажмёт «Сообщили гостю».

Тенантная по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права роли
приложения — через ALTER DEFAULT PRIVILEGES миграции 0002. `request_id` — без FK, как
у `request_origins`: канал не связывает свою схему с таблицей чужого модуля. Текста гостя
нет — вид итога, причина и ссылка на заявку; носителем ПД таблица не является.
Одна строка на итог — уникальность `(tenant_id, idempotency_key)`, ключ — от ключа итога.

Схема обратно-совместима: новая таблица, которую старый образ не читает. Бэкфилла нет —
до этой миграции такие итоги видел только журнал. Downgrade удаляет таблицу: теряются
неотмеченные плашки.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0115"
down_revision = "0114"
branch_labels = None
depends_on = None

_TABLE = "guest_undelivered_notices"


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
        _TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("notice_kind", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_TABLE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE}")),
        sa.UniqueConstraint(
            "tenant_id", "idempotency_key", name=op.f(f"uq_{_TABLE}_tenant_id")
        ),
    )
    op.create_index(op.f(f"ix_{_TABLE}_tenant_id"), _TABLE, ["tenant_id"])
    op.create_index(op.f(f"ix_{_TABLE}_request_id"), _TABLE, ["request_id"])
    _apply_tenant_rls(_TABLE)


def downgrade() -> None:
    # Политика, индексы и ограничения удаляются вместе с таблицей.
    op.drop_table(_TABLE)
