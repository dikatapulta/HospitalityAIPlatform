"""самозаселение: приглашения к заезду, ссылки заезда, отказы от писем; stay_bind_links.ask_room

Revision ID: 0126
Revises: 0122
Create Date: 2026-12-23

Spec 0101 §4 (issue #1550, ADR-033), модуль `prearrival`:

- `arrival_invites` — приглашение к заезду: бронь из отчёта заездов Opera (номер брони
  уникален в отеле), дата заезда, состояние, состояние письма (пишет #1553), HMAC адреса
  (пишет #1553), счётчик отчётов без брони, когда увидено проживание брони и Stay первой
  привязанной ссылки (без FK — граница модулей);
- `arrival_links` — ссылки заезда приглашения: SHA-256 токена (уникален в отеле), чем
  доставлена, неверные номера комнаты, замок, погашение;
- `arrival_optouts` — HMAC адресов, отказавшихся от писем (пишет #1553);
- `prearrival_sync_state` — строка на отель: последний применённый отчёт заездов.

Все четыре тенантные, RLS по канону 0002. Той же миграцией `stay_bind_links.ask_room`
(модуль guests): ссылка заезда, привязанная к Stay, новое устройство пускает только
с номером комнаты; `server_default false` остаётся навсегда — старый образ в окне деплоя
пишет листки ресепшена, не зная колонки. Шаг обратно-совместим; downgrade снимает колонку
и таблицы вместе с политиками и индексами — привязанные ссылки заезда тогда входят без
комнаты, поэтому откат — только пока ссылки заезда не выпускались (листок — #1552).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.schema import SchemaItem

revision = "0126"
down_revision = "0122"
branch_labels = None
depends_on = None

_INVITES = "arrival_invites"
_LINKS = "arrival_links"
_OPTOUTS = "arrival_optouts"
_STATE = "prearrival_sync_state"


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


def _utc(name: str, *, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _enum(name: str, type_name: str, *values: str) -> sa.Column[object]:
    return sa.Column(
        name, sa.Enum(*values, name=type_name, native_enum=False, length=16), nullable=False
    )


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


def _counter(name: str) -> sa.Column[object]:
    return sa.Column(name, sa.SmallInteger(), nullable=False, server_default=sa.text("0"))


def upgrade() -> None:
    op.create_table(
        _INVITES,
        *_tenant(_INVITES),
        sa.Column("booking_ref", sa.String(length=64), nullable=False),
        sa.Column("arrival_date", sa.Date(), nullable=False),
        _enum("state", "arrival_invite_state", "expected", "expired"),
        _enum("message_state", "arrival_message_state", "none"),
        sa.Column("email_hmac", sa.String(length=64), nullable=True),
        _counter("missed_snapshots"),
        _utc("stay_seen_at"),
        sa.Column("attached_stay_id", sa.Uuid(), nullable=True),
        _utc("expired_at"),
        _utc("created_at", nullable=False),
        _utc("updated_at", nullable=False),
    )
    op.create_index(op.f(f"ix_{_INVITES}_tenant_id"), _INVITES, ["tenant_id"])
    op.create_index(op.f(f"ix_{_INVITES}_arrival_date"), _INVITES, ["arrival_date"])
    op.create_index(
        "uq_arrival_invites_tenant_booking", _INVITES, ["tenant_id", "booking_ref"], unique=True
    )
    _apply_tenant_rls(_INVITES)

    op.create_table(
        _LINKS,
        *_tenant(_LINKS),
        sa.Column("invite_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        _enum("delivered_via", "arrival_link_delivery", "paper", "email"),
        _counter("room_attempts"),
        _utc("locked_at"),
        _utc("revoked_at"),
        _utc("created_at", nullable=False),
        sa.ForeignKeyConstraint(
            ["invite_id"],
            [f"{_INVITES}.id"],
            name=op.f(f"fk_{_LINKS}_invite_id_{_INVITES}"),
            ondelete="CASCADE",
        ),
    )
    op.create_index(op.f(f"ix_{_LINKS}_tenant_id"), _LINKS, ["tenant_id"])
    op.create_index(op.f(f"ix_{_LINKS}_invite_id"), _LINKS, ["invite_id"])
    op.create_index(
        "uq_arrival_links_tenant_token", _LINKS, ["tenant_id", "token_hash"], unique=True
    )
    _apply_tenant_rls(_LINKS)

    op.create_table(
        _OPTOUTS,
        *_tenant(_OPTOUTS),
        sa.Column("email_hmac", sa.String(length=64), nullable=False),
        _utc("created_at", nullable=False),
    )
    op.create_index(op.f(f"ix_{_OPTOUTS}_tenant_id"), _OPTOUTS, ["tenant_id"])
    op.create_index(
        "uq_arrival_optouts_tenant_email", _OPTOUTS, ["tenant_id", "email_hmac"], unique=True
    )
    _apply_tenant_rls(_OPTOUTS)

    op.create_table(
        _STATE,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("last_source_id", sa.Uuid(), nullable=True),
        _utc("last_applied_at"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_STATE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f(f"pk_{_STATE}")),
    )
    _apply_tenant_rls(_STATE)

    op.add_column(
        "stay_bind_links",
        sa.Column("ask_room", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("stay_bind_links", "ask_room")
    # Политики и индексы удаляются вместе с таблицами.
    op.drop_table(_STATE)
    op.drop_table(_OPTOUTS)
    op.drop_table(_LINKS)
    op.drop_table(_INVITES)
