"""channels: WhatsApp — номер гостя и окно 24 часа, счётчик отправленных

Revision ID: 0102
Revises: 0101
Create Date: 2026-12-16

Spec 0102 §5 (issue #1192):

- `whatsapp_contacts` — номер гостя (`wa_id`, ПД — docs/PII_REGISTRY.md), язык, выбранный
  кнопкой согласия, и время последнего сообщения гостя. Ключ — диалог, `ON DELETE CASCADE`:
  номер живёт, пока жив диалог, и уходит вместе с ним по ретеншну;
- `whatsapp_sent_messages` — отправленные сообщения для счётчика расходов: wamid, вид,
  тариф Meta из статуса. Без ПД.

Обе тенантные по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права роли
приложения — через ALTER DEFAULT PRIVILEGES миграции 0002. Схема обратно-совместима: новые
таблицы, которые старый образ не читает. Бэкфилла нет — канала до этой миграции не было.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0102"
down_revision = "0101"
branch_labels = None
depends_on = None

_CONTACTS = "whatsapp_contacts"
_SENT = "whatsapp_sent_messages"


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
        _CONTACTS,
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("wa_id", sa.String(length=32), nullable=False),
        sa.Column("language", sa.String(length=8), nullable=True),
        sa.Column("last_inbound_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f(f"fk_{_CONTACTS}_conversation_id_conversations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_CONTACTS}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("conversation_id", name=op.f(f"pk_{_CONTACTS}")),
    )
    op.create_index(op.f(f"ix_{_CONTACTS}_tenant_id"), _CONTACTS, ["tenant_id"])
    _apply_tenant_rls(_CONTACTS)

    op.create_table(
        _SENT,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("wamid", sa.String(length=128), nullable=False),
        sa.Column("message_type", sa.String(length=16), nullable=False),
        sa.Column("template_name", sa.String(length=512), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=True),
        sa.Column("billable", sa.Boolean(), nullable=True),
        sa.Column("pricing_category", sa.String(length=32), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_SENT}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_SENT}")),
        sa.UniqueConstraint("tenant_id", "wamid", name=op.f(f"uq_{_SENT}_tenant_id")),
    )
    op.create_index(op.f(f"ix_{_SENT}_tenant_id"), _SENT, ["tenant_id"])
    # Счётчик читает «с начала месяца».
    op.create_index(op.f(f"ix_{_SENT}_sent_at"), _SENT, ["sent_at"])
    _apply_tenant_rls(_SENT)


def downgrade() -> None:
    # Политики и индексы удаляются вместе с таблицами.
    op.drop_table(_SENT)
    op.drop_table(_CONTACTS)
