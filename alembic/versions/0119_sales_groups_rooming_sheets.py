"""продажи: группа — сроки, список гостей с версиями, лист для служб и «Принято»

Revision ID: 0119
Revises: 0117
Create Date: 2026-12-18

Spec 0098 §6, spec 0108 §5 (issue #1515, этап 2 spec 0109):

- `sales_groups` — сроки группы, поставленные рукой (придержка, предоплата, список гостей,
  бесплатное уменьшение); пусто — срок по правилу отеля. Одна строка на запрос (каскад).
- `sales_rooming_versions` — версия списка гостей: номер, отпечаток строк (тот же список второй
  версии не даёт), число гостей и номеров, замечания проверки кодами и номерами строк.
- `sales_rooming_rows` — строки версии: только колонки шаблона (фамилия, имя, тип номера, заезд,
  выезд, сосед, примечание) и результат загрузки в PMS по строке; «не приняла» — с причиной.
  ПД гостя: срок — как у данных гостя, от выезда группы (проход ретеншна).
- `sales_sheets` — версии листа для служб: даты, гостей, номера по типам, пожелания, службы-
  получатели, версия списка для ресепшена, строки «что изменилось».
- `sales_sheet_acks` — «Принято» службы по версии листа, одна на службу.

RLS новых таблиц — по канону 0002. Шаг обратно-совместим: старый образ новых таблиц не видит.
Downgrade удаляет их вместе с данными (раздел у отеля выключен до допсоглашения, spec 0098 §9).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import SchemaItem

revision = "0119"
down_revision = "0117"
branch_labels = None
depends_on = None

_INQUIRIES = "sales_inquiries"
_GROUPS = "sales_groups"
_VERSIONS = "sales_rooming_versions"
_ROWS = "sales_rooming_rows"
_SHEETS = "sales_sheets"
_ACKS = "sales_sheet_acks"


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


def _text(name: str, length: int = 100, *, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, sa.String(length=length), nullable=nullable)


def _jsonb(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(
        name,
        postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text("'[]'::jsonb"),
        nullable=nullable,
    )


def _create_groups_and_rooming() -> None:
    op.create_table(
        _GROUPS,
        *_tenant(_GROUPS),
        *_parent(_GROUPS, "inquiry_id", _INQUIRIES),
        sa.Column("hold_until", sa.Date(), nullable=True),
        sa.Column("prepayment_due", sa.Date(), nullable=True),
        sa.Column("final_list_due", sa.Date(), nullable=True),
        sa.Column("free_reduction_until", sa.Date(), nullable=True),
        _utc("updated_at"),
        *_user(_GROUPS, "updated_by_user_id", nullable=False),
        sa.UniqueConstraint("inquiry_id", name="uq_sales_groups_inquiry_id"),
    )
    _indexes(_GROUPS)
    op.create_table(
        _VERSIONS,
        *_tenant(_VERSIONS),
        *_parent(_VERSIONS, "inquiry_id", _INQUIRIES),
        sa.Column("version", sa.Integer(), nullable=False),
        _text("content_hash", 64, nullable=False),
        sa.Column("rows_count", sa.Integer(), nullable=False),
        sa.Column("rooms_count", sa.Integer(), nullable=False),
        _jsonb("remarks"),
        _utc("created_at"),
        *_user(_VERSIONS, "created_by_user_id", nullable=False),
        sa.UniqueConstraint("inquiry_id", "version", name="uq_sales_rooming_versions_version"),
    )
    _indexes(_VERSIONS, "inquiry_id")
    op.create_table(
        _ROWS,
        *_tenant(_ROWS),
        *_parent(_ROWS, "version_id", _VERSIONS),
        sa.Column("line", sa.Integer(), nullable=False),
        _text("last_name", nullable=False),
        _text("first_name"),
        _text("room_type"),
        sa.Column("check_in", sa.Date(), nullable=True),
        sa.Column("check_out", sa.Date(), nullable=True),
        _text("roommate"),
        _text("note"),
        sa.Column(
            "pms_status",
            sa.Enum(
                "accepted",
                "rejected",
                "manual",
                name="sales_pms_row_status",
                native_enum=False,
                length=16,
            ),
            nullable=True,
        ),
        _text("pms_reason", 200),
        _utc("pms_marked_at", nullable=True),
        *_user(_ROWS, "pms_marked_by_user_id"),
        sa.CheckConstraint(
            "(pms_status = 'rejected') = (pms_reason IS NOT NULL)",
            name=op.f(f"ck_{_ROWS}_rejected_has_reason"),
        ),
    )
    _indexes(_ROWS, "version_id")


def _create_sheets() -> None:
    op.create_table(
        _SHEETS,
        *_tenant(_SHEETS),
        *_parent(_SHEETS, "inquiry_id", _INQUIRIES),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("arrival_date", sa.Date(), nullable=False),
        _text("arrival_time", 5),
        sa.Column("departure_date", sa.Date(), nullable=False),
        sa.Column("guests", sa.Integer(), nullable=False),
        sa.Column("rooms", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        _text("early_check_in", 200),
        _text("late_check_out", 200),
        _text("meals", 500),
        _text("wishes", 1000),
        *_user(_SHEETS, "manager_user_id"),
        sa.Column("services", postgresql.ARRAY(sa.String(length=63)), nullable=False),
        sa.Column("rooming_version_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["rooming_version_id"],
            [f"{_VERSIONS}.id"],
            name=op.f(f"fk_{_SHEETS}_rooming_version_id_{_VERSIONS}"),
            ondelete="SET NULL",
        ),
        _jsonb("changes"),
        _utc("sent_at"),
        *_user(_SHEETS, "sent_by_user_id", nullable=False),
        *_user(_SHEETS, "on_behalf_of_user_id"),
        sa.UniqueConstraint("inquiry_id", "version", name="uq_sales_sheets_version"),
        sa.CheckConstraint(
            "departure_date > arrival_date", name=op.f(f"ck_{_SHEETS}_departure_after_arrival")
        ),
    )
    _indexes(_SHEETS, "inquiry_id")
    op.create_table(
        _ACKS,
        *_tenant(_ACKS),
        *_parent(_ACKS, "sheet_id", _SHEETS),
        _text("service_key", 63, nullable=False),
        *_user(_ACKS, "user_id", nullable=False),
        _utc("acked_at"),
        sa.UniqueConstraint("sheet_id", "service_key", name="uq_sales_sheet_acks_service"),
    )
    _indexes(_ACKS, "sheet_id")


def upgrade() -> None:
    _create_groups_and_rooming()
    _create_sheets()


def downgrade() -> None:
    # Политики и индексы удаляются вместе с таблицами.
    for table in (_ACKS, _SHEETS, _ROWS, _VERSIONS, _GROUPS):
        op.drop_table(table)
