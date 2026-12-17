"""продажи: коммерческое предложение — версии-снимки и их строки

Revision ID: 0112
Revises: 0111
Create Date: 2026-12-17

Spec 0106 §3 (issue #1600):

- `sales_quotes` — версия предложения запроса: номер версии, статус, срок действия, условия,
  «цены с НДС», итог; кто утвердил, вернул, отправил, отметил ответ клиента; какой версией
  заменена. Одна «живая» версия (черновик — отправлено) и одна принятая на запрос — частичные
  уникальные индексы: две вкладки не создадут двух черновиков.
- `sales_quote_lines` — строки снимка: номера (`room`) или смета (`event`), скидка, сумма.

`sales_inquiry_lines` уходит: расчёт запроса теперь — строки черновика (spec 0106 §2 п. 1).
Её строки переносятся черновиком версии 1 по канону `_backfill_tenant_table` (0002): у отеля
раздел нигде не включён, но на staging строки бывают. Срок действия перенесённого черновика —
7 дней от даты базы, менеджер поправит. Downgrade возвращает строки номеров последней версии
в `sales_inquiry_lines`; строки сметы, скидки и история версий теряются.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.sql.schema import SchemaItem

revision = "0112"
down_revision = "0111"
branch_labels = None
depends_on = None

_QUOTES = "sales_quotes"
_LINES = "sales_quote_lines"
_OLD_LINES = "sales_inquiry_lines"
_LIVE_STATUSES = "status IN ('draft', 'pending', 'approved', 'sent')"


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


def _backfill_tenant_table(sql: str) -> None:
    """КАНОН (копия из миграции 0002 — см. обоснование в её докстринге)."""
    op.execute("SET LOCAL row_security = off")
    op.execute(sql)
    op.execute("SET LOCAL row_security = on")


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=16)


def _utc(name: str, *, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _money(name: str, *, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, sa.Numeric(precision=12, scale=2), nullable=nullable)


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
    return [
        sa.Column(column, sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            [column],
            [f"{parent}.id"],
            name=op.f(f"fk_{table}_{column}_{parent}"),
            ondelete="CASCADE",
        ),
    ]


def _user(table: str, column: str) -> list[SchemaItem]:
    return [
        sa.Column(column, sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint([column], ["users.id"], name=op.f(f"fk_{table}_{column}_users")),
    ]


def _check(table: str, name: str, condition: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(condition, name=op.f(f"ck_{table}_{name}"))


def _create_quotes() -> None:
    statuses = ("draft", "pending", "approved", "sent", "accepted", "declined", "expired")
    op.create_table(
        _QUOTES,
        *_tenant(_QUOTES),
        *_parent(_QUOTES, "inquiry_id", "sales_inquiries"),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", _enum("sales_quote_status", *statuses, "replaced"), nullable=False),
        sa.Column("valid_until", sa.Date(), nullable=False),
        sa.Column("payment_terms", sa.String(length=2000), nullable=True),
        sa.Column("cancellation_terms", sa.String(length=2000), nullable=True),
        sa.Column("prices_include_vat", sa.Boolean(), nullable=False),
        _money("total", nullable=False),
        sa.Column("needs_approval", sa.Boolean(), nullable=True),
        *_user(_QUOTES, "created_by_user_id"),
        *_user(_QUOTES, "edited_by_user_id"),
        _utc("submitted_at"),
        *_user(_QUOTES, "approved_by_user_id"),
        _utc("approved_at"),
        sa.Column("approval_comment", sa.String(length=500), nullable=True),
        sa.Column("approved_by_author", sa.Boolean(), server_default=sa.false(), nullable=False),
        *_user(_QUOTES, "returned_by_user_id"),
        _utc("returned_at"),
        sa.Column("return_comment", sa.String(length=500), nullable=True),
        *_user(_QUOTES, "sent_by_user_id"),
        _utc("sent_at"),
        sa.Column("sent_message_id", sa.Uuid(), nullable=True),
        *_user(_QUOTES, "answered_by_user_id"),
        _utc("answered_at"),
        sa.Column("answer_basis", sa.String(length=255), nullable=True),
        sa.Column("replaced_by_version", sa.Integer(), nullable=True),
        _utc("created_at", nullable=False),
        _utc("updated_at", nullable=False),
        _check(_QUOTES, "version_positive", "version > 0"),
        _check(_QUOTES, "total_not_negative", "total >= 0"),
        _check(
            _QUOTES,
            "replaced_has_version",
            "(status = 'replaced') = (replaced_by_version IS NOT NULL)",
        ),
        _check(_QUOTES, "approved_has_time", "status <> 'approved' OR approved_at IS NOT NULL"),
        _check(
            _QUOTES,
            "sent_has_time",
            "status NOT IN ('sent', 'accepted', 'declined') OR sent_at IS NOT NULL",
        ),
        _check(
            _QUOTES,
            "answer_has_basis",
            "status NOT IN ('accepted', 'declined') OR answer_basis IS NOT NULL",
        ),
        sa.UniqueConstraint("inquiry_id", "version", name="uq_sales_quotes_version"),
    )
    for column in ("tenant_id", "inquiry_id"):
        op.create_index(op.f(f"ix_{_QUOTES}_{column}"), _QUOTES, [column])
    op.create_index(
        "uq_sales_quotes_live",
        _QUOTES,
        ["inquiry_id"],
        unique=True,
        postgresql_where=sa.text(_LIVE_STATUSES),
    )
    op.create_index(
        "uq_sales_quotes_accepted",
        _QUOTES,
        ["inquiry_id"],
        unique=True,
        postgresql_where=sa.text("status = 'accepted'"),
    )
    _apply_tenant_rls(_QUOTES)


def _create_lines() -> None:
    event_kinds = ("rent", "per_guest", "item", "service_charge")
    op.create_table(
        _LINES,
        *_tenant(_LINES),
        *_parent(_LINES, "quote_id", _QUOTES),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("kind", _enum("sales_quote_line_kind", "room", "event"), nullable=False),
        sa.Column("room_type", sa.String(length=63), nullable=True),
        sa.Column("rooms", sa.Integer(), nullable=True),
        sa.Column("comp_rooms", sa.Integer(), nullable=True),
        sa.Column("check_in", sa.Date(), nullable=True),
        sa.Column("check_out", sa.Date(), nullable=True),
        sa.Column("included", sa.String(length=255), nullable=True),
        sa.Column("event_kind", _enum("sales_event_line_kind", *event_kinds), nullable=True),
        sa.Column("title", sa.String(length=120), nullable=True),
        sa.Column("quantity", sa.Numeric(precision=10, scale=2), nullable=True),
        _money("price"),
        _money("discount", nullable=False),
        _money("amount"),
        _check(
            _LINES,
            "room_fields",
            "(kind = 'room') = (room_type IS NOT NULL AND rooms IS NOT NULL"
            " AND comp_rooms IS NOT NULL AND check_in IS NOT NULL AND check_out IS NOT NULL)",
        ),
        _check(
            _LINES,
            "event_fields",
            "(kind = 'event') = (event_kind IS NOT NULL AND title IS NOT NULL"
            " AND quantity IS NOT NULL)",
        ),
        _check(_LINES, "check_out_after_check_in", "check_out > check_in"),
        _check(_LINES, "rooms_positive", "rooms > 0"),
        _check(_LINES, "comp_rooms_range", "comp_rooms >= 0 AND comp_rooms <= rooms"),
        _check(_LINES, "quantity_positive", "quantity > 0"),
        _check(_LINES, "money_not_negative", "price >= 0 AND discount >= 0 AND amount >= 0"),
        _check(
            _LINES,
            "service_charge_percent",
            "event_kind IS DISTINCT FROM 'service_charge' OR (price <= 100 AND discount = 0)",
        ),
        sa.UniqueConstraint("quote_id", "position", name="uq_sales_quote_lines_position"),
    )
    for column in ("tenant_id", "quote_id"):
        op.create_index(op.f(f"ix_{_LINES}_{column}"), _LINES, [column])
    _apply_tenant_rls(_LINES)


def _move_inquiry_lines() -> None:
    """Строки расчёта запроса → черновик версии 1 с теми же строками (канон бэкфилла)."""
    _backfill_tenant_table(
        f"""
        INSERT INTO {_QUOTES} (id, tenant_id, inquiry_id, version, status, valid_until,
            prices_include_vat, total, created_by_user_id, edited_by_user_id,
            approved_by_author, created_at, updated_at)
        SELECT gen_random_uuid(), i.tenant_id, i.id, 1, 'draft', CURRENT_DATE + 7, true,
            COALESCE((SELECT SUM(ROUND((l.rooms - l.comp_rooms) * (l.check_out - l.check_in)
                * l.rate, 0)) FROM {_OLD_LINES} l WHERE l.inquiry_id = i.id), 0),
            i.created_by_user_id, i.created_by_user_id, false, now(), now()
        FROM sales_inquiries i
        WHERE EXISTS (SELECT 1 FROM {_OLD_LINES} l WHERE l.inquiry_id = i.id)
        """
    )
    _backfill_tenant_table(
        f"""
        INSERT INTO {_LINES} (id, tenant_id, quote_id, position, kind, room_type, rooms,
            comp_rooms, check_in, check_out, price, discount, amount)
        SELECT gen_random_uuid(), l.tenant_id, q.id, l.position, 'room', l.room_type, l.rooms,
            l.comp_rooms, l.check_in, l.check_out, l.rate, 0,
            ROUND((l.rooms - l.comp_rooms) * (l.check_out - l.check_in) * l.rate, 0)
        FROM {_OLD_LINES} l JOIN {_QUOTES} q ON q.inquiry_id = l.inquiry_id AND q.version = 1
        """
    )


def _create_old_lines() -> None:
    """`sales_inquiry_lines` как в 0106 — для downgrade."""
    op.create_table(
        _OLD_LINES,
        *_tenant(_OLD_LINES),
        *_parent(_OLD_LINES, "inquiry_id", "sales_inquiries"),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("room_type", sa.String(length=63), nullable=False),
        sa.Column("rooms", sa.Integer(), nullable=False),
        sa.Column("comp_rooms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("check_in", sa.Date(), nullable=False),
        sa.Column("check_out", sa.Date(), nullable=False),
        sa.Column("rate", sa.Numeric(precision=12, scale=2), nullable=True),
        _check(_OLD_LINES, "check_out_after_check_in", "check_out > check_in"),
        _check(_OLD_LINES, "comp_rooms_range", "comp_rooms >= 0 AND comp_rooms <= rooms"),
        _check(_OLD_LINES, "rate_not_negative", "rate >= 0"),
        _check(_OLD_LINES, "rooms_positive", "rooms > 0"),
        sa.UniqueConstraint("inquiry_id", "position", name="uq_sales_inquiry_lines_position"),
    )
    for column in ("tenant_id", "inquiry_id"):
        op.create_index(op.f(f"ix_{_OLD_LINES}_{column}"), _OLD_LINES, [column])
    _apply_tenant_rls(_OLD_LINES)


def upgrade() -> None:
    _create_quotes()
    _create_lines()
    _move_inquiry_lines()
    op.drop_table(_OLD_LINES)


def downgrade() -> None:
    _create_old_lines()
    _backfill_tenant_table(
        f"""
        INSERT INTO {_OLD_LINES} (id, tenant_id, inquiry_id, position, room_type, rooms,
            comp_rooms, check_in, check_out, rate)
        SELECT gen_random_uuid(), l.tenant_id, q.inquiry_id,
            ROW_NUMBER() OVER (PARTITION BY q.id ORDER BY l.position), l.room_type, l.rooms,
            l.comp_rooms, l.check_in, l.check_out, l.price
        FROM {_LINES} l JOIN {_QUOTES} q ON q.id = l.quote_id
        WHERE l.kind = 'room' AND q.version = (
            SELECT MAX(q2.version) FROM {_QUOTES} q2 WHERE q2.inquiry_id = q.inquiry_id)
        """
    )
    # Политики и индексы удаляются вместе с таблицами.
    op.drop_table(_LINES)
    op.drop_table(_QUOTES)
