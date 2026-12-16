"""продажи: клиенты, запросы, строки расчёта, отметки шагов, вехи оплаты, отметка доступа

Revision ID: 0106
Revises: 0105
Create Date: 2026-12-16

Spec 0098 §3, §4, §9 (issue #1512, ADR-030):

- `sales_clients` — клиент: вид, название, БИН/ИИН (12 цифр), сегмент и источник — ключи из
  списков отеля, ответственный менеджер, «Что помнить» шифртекстом. `sales_contacts` —
  контактные лица (каскад от клиента), `sales_agreements` — условия договора: номер, срок,
  тарифы JSONB, условия, комиссия.
- `sales_inquiries` — запрос: номер «П-{n}» (UNIQUE в отеле), отдел, вид, источник, статус,
  клиент и контакт (SET NULL), даты и числа, менеджер, отказ с причиной (CHECK: причина есть
  ровно у `lost`), связанный запрос, «одна группа», заявка в службе бронирования.
  `sales_inquiry_lines` — строки расчёта, `sales_milestones` — отметки шагов (одна на ключ),
  `sales_payments` — вехи оплаты; все три — каскадом от запроса.
- `tenant_memberships.sales_access VARCHAR(16)[] NOT NULL DEFAULT '{}'` — отметка доступа.
  Таблица — whitelist-исключение P-4 без RLS (миграция 0017). Бэкфилла нет: отметку ставит
  менеджер руками.

RLS новых таблиц — по канону 0002. Шаг обратно-совместим: старый образ новых таблиц не видит,
членства вставляет без колонки — её умолчание остаётся навсегда (довод миграции 0033).
Downgrade удаляет таблицы с данными раздела и отметки: раздел выключен флагом
`sales_enabled`, пока отель не подписал допсоглашение (spec 0098 §9).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import SchemaItem

revision = "0106"
down_revision = "0105"
branch_labels = None
depends_on = None

_CLIENTS = "sales_clients"
_CONTACTS = "sales_contacts"
_AGREEMENTS = "sales_agreements"
_INQUIRIES = "sales_inquiries"
_LINES = "sales_inquiry_lines"
_MILESTONES = "sales_milestones"
_PAYMENTS = "sales_payments"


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


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=16)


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
    """Колонка-ссылка на строку раздела с каскадом: строка живёт, пока жив родитель."""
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


def _indexes(table: str, *columns: str) -> None:
    for column in ("tenant_id", *columns):
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column])
    _apply_tenant_rls(table)


def _create_clients() -> None:
    op.create_table(
        _CLIENTS,
        *_tenant(_CLIENTS),
        sa.Column(
            "kind", _enum("sales_client_kind", "company", "agency", "private"), nullable=False
        ),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("bin_iin", sa.String(length=12), nullable=True),
        sa.Column("segment_key", sa.String(length=32), nullable=True),
        sa.Column("source_key", sa.String(length=32), nullable=True),
        *_user(_CLIENTS, "manager_user_id"),
        sa.Column("remember_ciphertext", sa.LargeBinary(), nullable=True),
        _utc("created_at"),
        _utc("updated_at"),
        _check(_CLIENTS, "bin_iin_digits", "bin_iin ~ '^[0-9]{12}$'"),
    )
    _indexes(_CLIENTS)
    op.create_table(
        _AGREEMENTS,
        *_tenant(_AGREEMENTS),
        *_parent(_AGREEMENTS, "client_id", _CLIENTS),
        sa.Column("number", sa.String(length=64), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=False),
        sa.Column("rates", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("included", sa.String(length=500), nullable=True),
        sa.Column("payment_terms", sa.String(length=500), nullable=True),
        sa.Column("cancellation_terms", sa.String(length=500), nullable=True),
        sa.Column("commission_percent", sa.Numeric(precision=5, scale=2), nullable=True),
        _utc("created_at"),
        _utc("updated_at"),
        _check(_AGREEMENTS, "commission_percent_range", "commission_percent BETWEEN 0 AND 100"),
        _check(_AGREEMENTS, "valid_to_after_valid_from", "valid_to >= valid_from"),
    )
    _indexes(_AGREEMENTS, "client_id")
    op.create_table(
        _CONTACTS,
        *_tenant(_CONTACTS),
        *_parent(_CONTACTS, "client_id", _CLIENTS),
        sa.Column("full_name", sa.String(length=255), nullable=False),
        sa.Column("position", sa.String(length=120), nullable=True),
        sa.Column("phone", sa.String(length=32), nullable=True),
        sa.Column("email", sa.String(length=254), nullable=True),
        sa.Column("language", sa.String(length=2), nullable=True),
        _utc("created_at"),
        _utc("updated_at"),
    )
    _indexes(_CONTACTS, "client_id")


def _create_inquiries() -> None:
    statuses = ("new", "in_work", "waiting_client", "confirmed", "closed", "lost", "transferred")
    sources = ("mail", "whatsapp", "phone", "booking_site", "site", "linkedin", "news", "other")
    op.create_table(
        _INQUIRIES,
        *_tenant(_INQUIRIES),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("department", _enum("sales_department", "rooms", "events"), nullable=False),
        sa.Column(
            "kind",
            _enum("sales_inquiry_kind", "group", "booking", "agreement", "event"),
            nullable=False,
        ),
        sa.Column("source", _enum("sales_inquiry_source", *sources), nullable=False),
        sa.Column("status", _enum("sales_inquiry_status", *statuses), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=True),
        sa.Column("contact_id", sa.Uuid(), nullable=True),
        sa.Column("summary", sa.String(length=500), nullable=False),
        sa.Column("check_in", sa.Date(), nullable=True),
        sa.Column("check_out", sa.Date(), nullable=True),
        sa.Column("rooms_count", sa.Integer(), nullable=True),
        sa.Column("guests_count", sa.Integer(), nullable=True),
        *_user(_INQUIRIES, "manager_user_id"),
        _utc("received_at"),
        _utc("first_reply_at", nullable=True),
        sa.Column("lost_reason", sa.String(length=32), nullable=True),
        sa.Column("linked_inquiry_id", sa.Uuid(), nullable=True),
        sa.Column("same_group_id", sa.Uuid(), nullable=True),
        sa.Column(
            "not_same_group_ids",
            postgresql.ARRAY(sa.Uuid()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("kept_in_sales", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("booking_request_id", sa.Uuid(), nullable=True),
        _utc("confirmed_at", nullable=True),
        _utc("closed_at", nullable=True),
        *_user(_INQUIRIES, "created_by_user_id"),
        _utc("created_at"),
        _utc("updated_at"),
        _check(_INQUIRIES, "lost_has_reason", "(status = 'lost') = (lost_reason IS NOT NULL)"),
        _check(_INQUIRIES, "check_out_after_check_in", "check_out > check_in"),
        _check(_INQUIRIES, "guests_count_positive", "guests_count > 0"),
        _check(_INQUIRIES, "rooms_count_positive", "rooms_count > 0"),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["sales_clients.id"],
            name=op.f("fk_sales_inquiries_client_id_sales_clients"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["contact_id"],
            ["sales_contacts.id"],
            name=op.f("fk_sales_inquiries_contact_id_sales_contacts"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["linked_inquiry_id"],
            ["sales_inquiries.id"],
            name=op.f("fk_sales_inquiries_linked_inquiry_id_sales_inquiries"),
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint("tenant_id", "number", name="uq_sales_inquiries_number"),
    )
    _indexes(_INQUIRIES, "client_id", "manager_user_id", "same_group_id", "status")


def _create_inquiry_rows() -> None:
    op.create_table(
        _LINES,
        *_tenant(_LINES),
        *_parent(_LINES, "inquiry_id", _INQUIRIES),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("room_type", sa.String(length=63), nullable=False),
        sa.Column("rooms", sa.Integer(), nullable=False),
        sa.Column("comp_rooms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("check_in", sa.Date(), nullable=False),
        sa.Column("check_out", sa.Date(), nullable=False),
        sa.Column("rate", sa.Numeric(precision=12, scale=2), nullable=True),
        _check(_LINES, "check_out_after_check_in", "check_out > check_in"),
        _check(_LINES, "comp_rooms_range", "comp_rooms >= 0 AND comp_rooms <= rooms"),
        _check(_LINES, "rate_not_negative", "rate >= 0"),
        _check(_LINES, "rooms_positive", "rooms > 0"),
        sa.UniqueConstraint("inquiry_id", "position", name="uq_sales_inquiry_lines_position"),
    )
    _indexes(_LINES, "inquiry_id")
    op.create_table(
        _MILESTONES,
        *_tenant(_MILESTONES),
        *_parent(_MILESTONES, "inquiry_id", _INQUIRIES),
        sa.Column("key", sa.String(length=32), nullable=False),
        sa.Column("value", sa.String(length=64), nullable=True),
        _utc("marked_at"),
        *_user(_MILESTONES, "marked_by_user_id"),
        sa.UniqueConstraint("inquiry_id", "key", name="uq_sales_milestones_key"),
    )
    _indexes(_MILESTONES, "inquiry_id")
    op.create_table(
        _PAYMENTS,
        *_tenant(_PAYMENTS),
        *_parent(_PAYMENTS, "inquiry_id", _INQUIRIES),
        sa.Column(
            "kind", _enum("sales_payment_kind", "prepayment", "balance", "refund"), nullable=False
        ),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        _utc("paid_at", nullable=True),
        *_user(_PAYMENTS, "paid_by_user_id"),
        sa.Column("basis", sa.String(length=255), nullable=True),
        _utc("created_at"),
        *_user(_PAYMENTS, "created_by_user_id"),
        _check(_PAYMENTS, "amount_positive", "amount > 0"),
    )
    _indexes(_PAYMENTS, "inquiry_id")


def upgrade() -> None:
    _create_clients()
    _create_inquiries()
    _create_inquiry_rows()
    op.add_column(
        "tenant_memberships",
        sa.Column(
            "sales_access",
            postgresql.ARRAY(sa.String(length=16)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    # Политики и индексы удаляются вместе с таблицами.
    op.drop_column("tenant_memberships", "sales_access")
    for table in (_PAYMENTS, _MILESTONES, _LINES, _INQUIRIES, _CONTACTS, _AGREEMENTS, _CLIENTS):
        op.drop_table(table)
