"""продажи: роли сделки, реквизиты, передачи, «Проверено в PMS», замещения, полномочия

Revision ID: 0113
Revises: 0111
Create Date: 2026-12-17

Spec 0098 §3–§5, spec 0108 §3–§4, spec 0100 §10 (issue #1599, задача Н-1 spec 0109):

- `sales_inquiries` — роли сделки `payer_client_id` и `recipient_client_id` (SET NULL; NULL —
  «тот же, кто заказчик») и `showroom_request_id` — строка 3D-витрины, владелец согласия
  посетителя (id без FK в чужой модуль, UNIQUE в отеле).
- `sales_client_requisites` — реквизиты клиента для счёта, одни на клиента (каскад), отметка
  «Проверено бухгалтером», код контрагента 1С.
- `sales_handovers` — смены ответственного запроса (каскад от запроса), заметка преемнику
  шифртекстом, «за кого» действовал заместитель.
- `sales_availability_checks` — «Проверено в PMS», одна на запрос (каскад): отпечаток расчёта,
  кто и когда, `cleared_at` — снята правкой дат или номеров.
- `sales_substitutions` — замещения: кого, кем, отдел, полномочия, дни отеля.
- `tenant_memberships.sales_access` — `VARCHAR(32)[]` вместо `VARCHAR(16)[]`: отметка несёт
  полномочия поверх уровня (`+transfer_accounting` — 20 знаков). Таблица — whitelist-исключение
  P-4 без RLS (миграция 0017).

RLS новых таблиц — по канону 0002. Шаг обратно-совместим: старый образ новых таблиц и колонок не
видит, незнакомые строки отметки (`accountant`, `+…`, `-…`) пропускает — откат доступа не
расширяет. Downgrade удаляет данные новых таблиц и колонок (раздел у отеля выключен до
допсоглашения, spec 0098 §9) и строки отметки длиннее 16 знаков — иначе колонку не сузить.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import SchemaItem

revision = "0113"
down_revision = "0111"
branch_labels = None
depends_on = None

_CLIENTS = "sales_clients"
_INQUIRIES = "sales_inquiries"
_REQUISITES = "sales_client_requisites"
_HANDOVERS = "sales_handovers"
_CHECKS = "sales_availability_checks"
_SUBSTITUTIONS = "sales_substitutions"
_MEMBERSHIPS = "tenant_memberships"
_ROLE_COLUMNS = ("payer_client_id", "recipient_client_id")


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


def _user(table: str, column: str, *, nullable: bool = True) -> list[SchemaItem]:
    return [
        sa.Column(column, sa.Uuid(), nullable=nullable),
        sa.ForeignKeyConstraint([column], ["users.id"], name=op.f(f"fk_{table}_{column}_users")),
    ]


def _indexes(table: str, *columns: str) -> None:
    for column in ("tenant_id", *columns):
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column])
    _apply_tenant_rls(table)


def _add_inquiry_columns() -> None:
    for column in _ROLE_COLUMNS:
        op.add_column(_INQUIRIES, sa.Column(column, sa.Uuid(), nullable=True))
        op.create_foreign_key(
            op.f(f"fk_{_INQUIRIES}_{column}_{_CLIENTS}"),
            _INQUIRIES,
            _CLIENTS,
            [column],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(op.f(f"ix_{_INQUIRIES}_{column}"), _INQUIRIES, [column])
    op.add_column(_INQUIRIES, sa.Column("showroom_request_id", sa.Uuid(), nullable=True))
    op.create_unique_constraint(
        "uq_sales_inquiries_showroom_request_id", _INQUIRIES, ["tenant_id", "showroom_request_id"]
    )


def _create_tables() -> None:
    op.create_table(
        _REQUISITES,
        *_tenant(_REQUISITES),
        *_parent(_REQUISITES, "client_id", _CLIENTS),
        sa.Column("legal_address", sa.String(length=500), nullable=False),
        sa.Column("iik", sa.String(length=34), nullable=False),
        sa.Column("bik", sa.String(length=11), nullable=False),
        sa.Column("bank_name", sa.String(length=255), nullable=False),
        sa.Column("onec_counterparty_code", sa.String(length=64), nullable=True),
        _utc("verified_at", nullable=True),
        *_user(_REQUISITES, "verified_by_user_id"),
        _utc("updated_at"),
        *_user(_REQUISITES, "updated_by_user_id", nullable=False),
        sa.UniqueConstraint("client_id", name="uq_sales_client_requisites_client_id"),
    )
    _indexes(_REQUISITES)
    op.create_table(
        _HANDOVERS,
        *_tenant(_HANDOVERS),
        *_parent(_HANDOVERS, "inquiry_id", _INQUIRIES),
        *_user(_HANDOVERS, "from_user_id"),
        *_user(_HANDOVERS, "to_user_id"),
        *_user(_HANDOVERS, "by_user_id", nullable=False),
        *_user(_HANDOVERS, "on_behalf_of_user_id"),
        sa.Column("note_ciphertext", sa.LargeBinary(), nullable=True),
        _utc("created_at"),
    )
    _indexes(_HANDOVERS, "inquiry_id")
    op.create_table(
        _CHECKS,
        *_tenant(_CHECKS),
        *_parent(_CHECKS, "inquiry_id", _INQUIRIES),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        _utc("checked_at"),
        *_user(_CHECKS, "checked_by_user_id", nullable=False),
        _utc("cleared_at", nullable=True),
        sa.UniqueConstraint("inquiry_id", name="uq_sales_availability_checks_inquiry_id"),
    )
    _indexes(_CHECKS)
    op.create_table(
        _SUBSTITUTIONS,
        *_tenant(_SUBSTITUTIONS),
        *_user(_SUBSTITUTIONS, "absent_user_id", nullable=False),
        *_user(_SUBSTITUTIONS, "deputy_user_id", nullable=False),
        sa.Column(
            "department",
            sa.Enum("rooms", "events", name="sales_department", native_enum=False, length=16),
            nullable=False,
        ),
        sa.Column("permissions", postgresql.ARRAY(sa.String(length=32)), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=False),
        *_user(_SUBSTITUTIONS, "created_by_user_id", nullable=False),
        _utc("created_at"),
        _utc("ended_at", nullable=True),
        sa.CheckConstraint(
            "ends_on >= starts_on", name=op.f(f"ck_{_SUBSTITUTIONS}_ends_on_not_before_starts_on")
        ),
        sa.CheckConstraint(
            "absent_user_id <> deputy_user_id",
            name=op.f(f"ck_{_SUBSTITUTIONS}_deputy_is_someone_else"),
        ),
    )
    _indexes(_SUBSTITUTIONS, "deputy_user_id")


def upgrade() -> None:
    _add_inquiry_columns()
    _create_tables()
    op.alter_column(
        _MEMBERSHIPS,
        "sales_access",
        type_=postgresql.ARRAY(sa.String(length=32)),
        existing_type=postgresql.ARRAY(sa.String(length=16)),
        existing_nullable=False,
        existing_server_default=sa.text("'{}'"),
    )


def downgrade() -> None:
    op.execute(
        f"UPDATE {_MEMBERSHIPS} SET sales_access = "
        "ARRAY(SELECT mark FROM unnest(sales_access) AS mark WHERE length(mark) <= 16) "
        "WHERE EXISTS (SELECT 1 FROM unnest(sales_access) AS mark WHERE length(mark) > 16)"
    )
    op.alter_column(
        _MEMBERSHIPS,
        "sales_access",
        type_=postgresql.ARRAY(sa.String(length=16)),
        existing_type=postgresql.ARRAY(sa.String(length=32)),
        existing_nullable=False,
        existing_server_default=sa.text("'{}'"),
    )
    # Политики и индексы удаляются вместе с таблицами.
    for table in (_SUBSTITUTIONS, _CHECKS, _HANDOVERS, _REQUISITES):
        op.drop_table(table)
    op.drop_constraint("uq_sales_inquiries_showroom_request_id", _INQUIRIES, type_="unique")
    op.drop_column(_INQUIRIES, "showroom_request_id")
    for column in _ROLE_COLUMNS:
        op.drop_index(op.f(f"ix_{_INQUIRIES}_{column}"), table_name=_INQUIRIES)
        op.drop_constraint(
            op.f(f"fk_{_INQUIRIES}_{column}_{_CLIENTS}"), _INQUIRIES, type_="foreignkey"
        )
        op.drop_column(_INQUIRIES, column)
