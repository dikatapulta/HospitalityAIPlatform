"""продажи: поступления и распределения вместо отметки «оплачено» у вехи

Revision ID: 0116
Revises: 0115
Create Date: 2026-12-17

Spec 0107 §3 (issue #1601, задача Н-3 spec 0109):

- `sales_receipts` — поступление: направление, источник, дата, сумма, плательщик, назначение,
  внешний id источника (ключ повтора — частичный UNIQUE (отель, источник, id) вне `manual`),
  состояние, «то же, что поступление …», «Это другое», «Оплата по закрытому запросу».
  `allocated_amount` — сумма распределений, CHECK — не больше суммы поступления.
- `sales_receipt_allocations` — распределение: поступление, веха, сумма, кто отнёс;
  подтверждение — кто, когда, «за кого», доказательство окна `staff_confirm`.
- `sales_payments` — версия предложения, номер счёта 1С, номер записки возврата,
  «Продолжить без полной оплаты» (кто, когда, причина), «за кого», доказательство окна у
  возврата. Колонки отметки `paid_at`, `paid_by_user_id`, `basis` уходят: каждая отметка
  становится поступлением «рукой» (id — id вехи, основание — номер платёжки) и подтверждённым
  распределением на всю сумму вехи. Раздел нигде не включён, кроме staging.

RLS новых таблиц — по канону 0002; перенос отметок — через `_backfill_tenant_table` (канон
0002). Downgrade возвращает отметку вехам, закрытым подтверждёнными деньгами полностью, и
удаляет поступления и распределения.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import SchemaItem

revision = "0116"
down_revision = "0115"
branch_labels = None
depends_on = None

_INQUIRIES = "sales_inquiries"
_PAYMENTS = "sales_payments"
_QUOTES = "sales_quotes"
_RECEIPTS = "sales_receipts"
_ALLOCATIONS = "sales_receipt_allocations"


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


def _utc(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=16)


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


def _ref(
    table: str, column: str, parent: str, *, nullable: bool = False, ondelete: str | None = None
) -> list[SchemaItem]:
    return [
        sa.Column(column, sa.Uuid(), nullable=nullable),
        sa.ForeignKeyConstraint(
            [column],
            [f"{parent}.id"],
            name=op.f(f"fk_{table}_{column}_{parent}"),
            ondelete=ondelete,
        ),
    ]


def _user(table: str, column: str, *, nullable: bool = True) -> list[SchemaItem]:
    return _ref(table, column, "users", nullable=nullable)


def _check(table: str, name: str, sql: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(sql, name=op.f(f"ck_{table}_{name}"))


def _indexes(table: str, *columns: str) -> None:
    for column in ("tenant_id", *columns):
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column])
    _apply_tenant_rls(table)


def _create_receipts() -> None:
    op.create_table(
        _RECEIPTS,
        *_tenant(_RECEIPTS),
        *_ref(_RECEIPTS, "inquiry_id", _INQUIRIES, nullable=True, ondelete="SET NULL"),
        sa.Column("direction", _enum("sales_receipt_direction", "in", "out"), nullable=False),
        sa.Column(
            "source",
            _enum("sales_receipt_source", "manual", "accounting", "provider"),
            nullable=False,
        ),
        sa.Column(
            "state",
            _enum("sales_receipt_state", "received", "foreign", "duplicate"),
            nullable=False,
        ),
        sa.Column("received_on", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column(
            "allocated_amount", sa.Numeric(12, 2), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("payer_name", sa.String(length=255), nullable=True),
        sa.Column("payer_bin_iin", sa.String(length=12), nullable=True),
        sa.Column("purpose", sa.String(length=500), nullable=True),
        sa.Column("external_id", sa.String(length=128), nullable=True),
        *_ref(_RECEIPTS, "same_as_receipt_id", _RECEIPTS, nullable=True),
        sa.Column(
            "not_same_receipt_ids",
            postgresql.ARRAY(sa.Uuid()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("closed_inquiry", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("foreign_reason", sa.String(length=500), nullable=True),
        *_user(_RECEIPTS, "decided_by_user_id"),
        _utc("decided_at", nullable=True),
        *_user(_RECEIPTS, "created_by_user_id"),
        _utc("created_at"),
        _check(_RECEIPTS, "amount_positive", "amount > 0"),
        _check(
            _RECEIPTS,
            "allocated_within_amount",
            "allocated_amount >= 0 AND allocated_amount <= amount",
        ),
        _check(
            _RECEIPTS,
            "duplicate_has_original",
            "(state = 'duplicate') = (same_as_receipt_id IS NOT NULL)",
        ),
        _check(
            _RECEIPTS, "foreign_has_reason", "(state = 'foreign') = (foreign_reason IS NOT NULL)"
        ),
        _check(
            _RECEIPTS, "external_id_from_source", "source = 'manual' OR external_id IS NOT NULL"
        ),
    )
    op.create_index(
        "uq_sales_receipts_external_id",
        _RECEIPTS,
        ["tenant_id", "source", "external_id"],
        unique=True,
        postgresql_where=sa.text("source <> 'manual'"),
    )
    _indexes(_RECEIPTS, "inquiry_id", "payer_bin_iin")


def _create_allocations() -> None:
    op.create_table(
        _ALLOCATIONS,
        *_tenant(_ALLOCATIONS),
        *_ref(_ALLOCATIONS, "receipt_id", _RECEIPTS, ondelete="CASCADE"),
        *_ref(_ALLOCATIONS, "payment_id", _PAYMENTS, ondelete="CASCADE"),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        *_user(_ALLOCATIONS, "allocated_by_user_id", nullable=False),
        _utc("allocated_at"),
        *_user(_ALLOCATIONS, "confirmed_by_user_id"),
        _utc("confirmed_at", nullable=True),
        *_user(_ALLOCATIONS, "on_behalf_of_user_id"),
        sa.Column("proof", postgresql.JSONB(), nullable=True),
        _check(_ALLOCATIONS, "amount_positive", "amount > 0"),
        _check(
            _ALLOCATIONS,
            "confirmed_has_author",
            "(confirmed_at IS NULL) = (confirmed_by_user_id IS NULL)",
        ),
    )
    _indexes(_ALLOCATIONS, "receipt_id", "payment_id")


def _add_payment_columns() -> None:
    op.add_column(_PAYMENTS, sa.Column("quote_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f(f"fk_{_PAYMENTS}_quote_id_{_QUOTES}"),
        _PAYMENTS,
        _QUOTES,
        ["quote_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(_PAYMENTS, sa.Column("invoice_number", sa.String(length=64), nullable=True))
    op.add_column(_PAYMENTS, sa.Column("memo_number", sa.String(length=32), nullable=True))
    op.add_column(_PAYMENTS, _utc("waived_at", nullable=True))
    op.add_column(_PAYMENTS, sa.Column("waive_reason", sa.String(length=500), nullable=True))
    for column in ("waived_by_user_id", "on_behalf_of_user_id"):
        op.add_column(_PAYMENTS, sa.Column(column, sa.Uuid(), nullable=True))
        op.create_foreign_key(
            op.f(f"fk_{_PAYMENTS}_{column}_users"), _PAYMENTS, "users", [column], ["id"]
        )
    op.add_column(_PAYMENTS, sa.Column("proof", postgresql.JSONB(), nullable=True))
    op.create_check_constraint(
        op.f(f"ck_{_PAYMENTS}_waived_has_reason"),
        _PAYMENTS,
        "(waived_at IS NULL) = (waive_reason IS NULL)",
    )


def _move_paid_marks() -> None:
    """Отметка «оплачено» → поступление рукой (id вехи) и подтверждённое распределение."""
    _backfill_tenant_table(
        f"""
        INSERT INTO {_RECEIPTS} (id, tenant_id, inquiry_id, direction, source, state,
            received_on, amount, allocated_amount, external_id, created_by_user_id, created_at)
        SELECT id, tenant_id, inquiry_id,
            CASE WHEN kind = 'refund' THEN 'out' ELSE 'in' END, 'manual', 'received',
            (paid_at AT TIME ZONE 'UTC')::date, amount, amount, basis, paid_by_user_id, paid_at
        FROM {_PAYMENTS} WHERE paid_at IS NOT NULL AND paid_by_user_id IS NOT NULL
        """
    )
    _backfill_tenant_table(
        f"""
        INSERT INTO {_ALLOCATIONS} (id, tenant_id, receipt_id, payment_id, amount,
            allocated_by_user_id, allocated_at, confirmed_by_user_id, confirmed_at)
        SELECT gen_random_uuid(), tenant_id, id, id, amount,
            paid_by_user_id, paid_at, paid_by_user_id, paid_at
        FROM {_PAYMENTS} WHERE paid_at IS NOT NULL AND paid_by_user_id IS NOT NULL
        """
    )


def upgrade() -> None:
    _add_payment_columns()
    _create_receipts()
    _create_allocations()
    _move_paid_marks()
    for column in ("paid_at", "paid_by_user_id", "basis"):
        op.drop_column(_PAYMENTS, column)


def downgrade() -> None:
    op.add_column(_PAYMENTS, _utc("paid_at", nullable=True))
    op.add_column(_PAYMENTS, sa.Column("paid_by_user_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f(f"fk_{_PAYMENTS}_paid_by_user_id_users"),
        _PAYMENTS,
        "users",
        ["paid_by_user_id"],
        ["id"],
    )
    op.add_column(_PAYMENTS, sa.Column("basis", sa.String(length=255), nullable=True))
    _backfill_tenant_table(
        f"""
        UPDATE {_PAYMENTS} AS p SET paid_at = c.confirmed_at,
            paid_by_user_id = c.confirmed_by_user_id, basis = 'spec 0107'
        FROM (
            SELECT DISTINCT ON (payment_id) payment_id, confirmed_at, confirmed_by_user_id,
                sum(amount) OVER (PARTITION BY payment_id) AS confirmed
            FROM {_ALLOCATIONS} WHERE confirmed_at IS NOT NULL
            ORDER BY payment_id, confirmed_at DESC
        ) AS c
        WHERE c.payment_id = p.id AND c.confirmed >= p.amount
        """
    )
    # Политики и индексы удаляются вместе с таблицами.
    op.drop_table(_ALLOCATIONS)
    op.drop_table(_RECEIPTS)
    op.drop_constraint(op.f(f"ck_{_PAYMENTS}_waived_has_reason"), _PAYMENTS, type_="check")
    for column in (
        "proof",
        "on_behalf_of_user_id",
        "waived_by_user_id",
        "waive_reason",
        "waived_at",
        "memo_number",
        "invoice_number",
        "quote_id",
    ):
        op.drop_column(_PAYMENTS, column)
