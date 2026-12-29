"""продажи: почта отдела — лента переписки запроса и «Входящие без запроса»

Revision ID: 0120
Revises: 0119
Create Date: 2026-12-18

Spec 0098 §3, §7 и spec 0100 §3 (issue #1516). Номер 0118 занят веткой #1514: кто сливается
вторым, ставит `down_revision` на миграцию первого; 0119 (#1515) уже в `main`.

- `sales_messages` — письма общего ящика отдела: входящие и исходящие, тема и текст —
  шифртекст, адреса — открыто (цепочка, контакт, стирание по адресу), вложения — список файлов
  `platform/files`. Без запроса — «Входящие без запроса». Ключ повтора — (отель, ящик,
  `Message-ID`); исход отправки — ровно у исходящего (CHECK).
- `sales_message_moves` — «Перенесено {кем, когда}»: строка видна в лентах обоих запросов.
- `sales_mailbox_state` — курсор адаптера, последняя удачная синхронизация и эпизод молчания
  ящика; ключ — (отель, ящик).

Таблицы новые, тенантные, RLS по канону 0002. Шаг обратно-совместим: старый образ новых
таблиц не видит. Downgrade удаляет таблицы с письмами — файлы вложений остаются строками
`uploaded_files` назначения `sales_attachment` до своего срока.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.schema import SchemaItem

revision = "0120"
down_revision = "0119"
branch_labels = None
depends_on = None

_MESSAGES = "sales_messages"
_MOVES = "sales_message_moves"
_STATE = "sales_mailbox_state"
_INQUIRIES = "sales_inquiries"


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


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=16)


def _tenant_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id"],
        ["tenants.id"],
        name=op.f(f"fk_{table}_tenant_id_tenants"),
        ondelete="CASCADE",
    )


def _inquiry(table: str, column: str, *, nullable: bool = True) -> list[SchemaItem]:
    return [
        sa.Column(column, sa.Uuid(), nullable=nullable),
        sa.ForeignKeyConstraint(
            [column],
            [f"{_INQUIRIES}.id"],
            name=op.f(f"fk_{table}_{column}_{_INQUIRIES}"),
            ondelete="CASCADE",
        ),
    ]


def _user(table: str, column: str, *, nullable: bool = True) -> list[SchemaItem]:
    return [
        sa.Column(column, sa.Uuid(), nullable=nullable),
        sa.ForeignKeyConstraint([column], ["users.id"], name=op.f(f"fk_{table}_{column}_users")),
    ]


def _indexes(table: str, *columns: str) -> None:
    for column in ("tenant_id", *columns):
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column])
    _apply_tenant_rls(table)


def _addresses(name: str) -> sa.Column[object]:
    return sa.Column(
        name,
        postgresql.ARRAY(sa.String(length=254)),
        server_default=sa.text("'{}'"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        _MESSAGES,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        _tenant_fk(_MESSAGES),
        *_inquiry(_MESSAGES, "inquiry_id"),
        sa.Column("department", _enum("sales_department", "rooms", "events"), nullable=False),
        sa.Column("channel", _enum("sales_message_channel", "mail"), nullable=False),
        sa.Column("direction", _enum("sales_message_direction", "in", "out"), nullable=False),
        sa.Column("mailbox", sa.String(length=254), nullable=False),
        sa.Column("external_id", sa.String(length=512), nullable=False),
        sa.Column(
            "thread_ids",
            postgresql.ARRAY(sa.String(length=512)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("from_address", sa.String(length=254), nullable=True),
        _addresses("to_addresses"),
        _addresses("cc_addresses"),
        sa.Column("subject_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("body_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column(
            "attachments",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        _utc("occurred_at"),
        sa.Column(
            "delivery",
            _enum("sales_message_delivery", "queued", "sent", "failed", "unknown"),
            nullable=True,
        ),
        _utc("delivered_at", nullable=True),
        *_user(_MESSAGES, "delivery_confirmed_by_user_id"),
        _utc("dismissed_at", nullable=True),
        *_user(_MESSAGES, "dismissed_by_user_id"),
        *_user(_MESSAGES, "created_by_user_id"),
        *_user(_MESSAGES, "on_behalf_of_user_id"),
        _utc("anonymized_at", nullable=True),
        _utc("created_at"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_MESSAGES}")),
        sa.UniqueConstraint(
            "tenant_id", "mailbox", "external_id", name="uq_sales_messages_external_id"
        ),
        sa.CheckConstraint(
            "(direction = 'out') = (delivery IS NOT NULL)",
            name=op.f(f"ck_{_MESSAGES}_out_has_delivery"),
        ),
    )
    _indexes(_MESSAGES, "inquiry_id")
    op.create_table(
        _MOVES,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        _tenant_fk(_MOVES),
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["message_id"],
            [f"{_MESSAGES}.id"],
            name=op.f(f"fk_{_MOVES}_message_id_{_MESSAGES}"),
            ondelete="CASCADE",
        ),
        *_inquiry(_MOVES, "from_inquiry_id"),
        *_inquiry(_MOVES, "to_inquiry_id"),
        *_user(_MOVES, "by_user_id", nullable=False),
        *_user(_MOVES, "on_behalf_of_user_id"),
        _utc("created_at"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_MOVES}")),
    )
    _indexes(_MOVES, "message_id", "from_inquiry_id", "to_inquiry_id")
    op.create_table(
        _STATE,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        _tenant_fk(_STATE),
        sa.Column("mailbox", sa.String(length=254), nullable=False),
        sa.Column("cursor", sa.String(length=255), nullable=True),
        _utc("last_synced_at", nullable=True),
        _utc("silence_alerted_at", nullable=True),
        _utc("created_at"),
        sa.PrimaryKeyConstraint("tenant_id", "mailbox", name=op.f(f"pk_{_STATE}")),
    )
    _apply_tenant_rls(_STATE)


def downgrade() -> None:
    # Политики и индексы удаляются вместе с таблицами.
    for table in (_STATE, _MOVES, _MESSAGES):
        op.drop_table(table)
