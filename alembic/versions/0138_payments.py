"""платежи: журнал платежей и отметка онлайн-оплаты у заявки

Revision ID: 0138
Revises: 0136
Create Date: 2026-12-23

Spec 0112 §3 (issue #1193, ADR-037):

- `payments` — платёж: за что (`purpose`, `reference_id`), сумма в тиынах, валюта, адаптер;
- `payment_events` — события платежа: выпуск ссылки, оплата, отказ, срок, возврат; UNIQUE
  `(tenant_id, provider_event_id)` и частичные UNIQUE — один выпуск ссылки и одна оплата на
  платёж, один итог на возврат;
- `service_requests.paid_online` — «Оплачено» поставил провайдер.

Обе новые таблицы тенантные, RLS по канону 0002. Финансовые записи неизменяемы (план,
Phase 3; ADR-037 п. 5): право UPDATE у роли приложения отозвано, как у ведомостей 0103;
DELETE остаётся — отель удаляется целиком (каскад от `tenants`). Новые таблицы и колонка
с умолчанием — шаг обратно-совместим. Downgrade удаляет таблицы с журналом и колонку.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0138"
down_revision = "0136"
branch_labels = None
depends_on = None

_PAYMENTS = "payments"
_EVENTS = "payment_events"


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


def upgrade() -> None:
    op.create_table(
        _PAYMENTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("reference_id", sa.Uuid(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("backend", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_payments_amount_positive")),
        _tenant_fk(_PAYMENTS),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payments")),
    )
    op.create_index(op.f("ix_payments_tenant_id"), _PAYMENTS, ["tenant_id"])
    op.create_index(
        "ix_payments_tenant_id_purpose_reference_id",
        _PAYMENTS,
        ["tenant_id", "purpose", "reference_id"],
    )

    op.create_table(
        _EVENTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("source", sa.String(length=24), nullable=False),
        sa.Column("provider_payment_id", sa.String(length=128), nullable=True),
        sa.Column("provider_event_id", sa.String(length=144), nullable=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("payment_url", sa.String(length=2048), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refund_id", sa.Uuid(), nullable=True),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "amount_minor IS NULL OR amount_minor > 0",
            name=op.f("ck_payment_events_amount_positive"),
        ),
        _tenant_fk(_EVENTS),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            [f"{_PAYMENTS}.id"],
            name=op.f("fk_payment_events_payment_id_payments"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], name=op.f("fk_payment_events_actor_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payment_events")),
        sa.UniqueConstraint(
            "tenant_id", "provider_event_id", name="uq_payment_events_tenant_id_provider_event_id"
        ),
    )
    op.create_index(op.f("ix_payment_events_tenant_id"), _EVENTS, ["tenant_id"])
    op.create_index(op.f("ix_payment_events_payment_id"), _EVENTS, ["payment_id"])
    op.create_index(
        "uq_payment_events_link_issued",
        _EVENTS,
        ["payment_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'link_issued'"),
    )
    op.create_index(
        "uq_payment_events_paid",
        _EVENTS,
        ["payment_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'paid'"),
    )
    op.create_index(
        "uq_payment_events_refund_done",
        _EVENTS,
        ["refund_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'refunded'"),
    )

    for table_name in (_PAYMENTS, _EVENTS):
        _apply_tenant_rls(table_name)
        op.execute(f"REVOKE UPDATE ON {table_name} FROM hospitality_app")

    op.add_column(
        "service_requests",
        sa.Column("paid_online", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("service_requests", "paid_online")
    op.drop_table(_EVENTS)
    op.drop_table(_PAYMENTS)
