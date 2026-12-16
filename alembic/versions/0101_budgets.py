"""budgets: бюджеты подразделений — данные модуля

Revision ID: 0101
Revises: 0100
Create Date: 2026-12-16

Spec 0093 §3 (issue #1317, PR 1 серии; слово основателя 16.12 — «делаем по умолчаниям»),
ADR-027. Пять тенантных таблиц модуля `budgets`, RLS по канону 0002:

- `departments` — подразделение: название (UNIQUE в отеле), действует ли;
- `department_owners` — распорядители подразделения, пара `(department_id, user_id)` UNIQUE;
- `budget_articles` — статьи отеля: название (UNIQUE в отеле), действует ли;
- `budget_allocations` — журнал лимитов, только вставка: сумма со знаком на период, вид
  (`limit` | `transfer`), пара переноса — общий `transfer_id`, основание — шифртекст;
- `purchases` — закупка, пара служебной записки: `memo_id` UNIQUE, номер записки снимком,
  подразделение, статья, период, сумма, «что закупаем» шифртекстом, состояние, превышение.

И `tenant_memberships.budget_access VARCHAR(16) NULL` — отметка `controller` | `viewer`
(§6); таблица — whitelist-исключение P-4 без RLS (миграция 0017).

Суммы — `NUMERIC(14,2)`. FK на `users` без каскада: учётки гасятся, а не удаляются
(ADR-008 §1). `purchases.memo_id` — `SET NULL`: записку стирает срок хранения (spec 0077 §8),
закупка с номером снимком остаётся. Обратно-совместим: старый образ таблиц не видит.
Downgrade стирает бюджеты целиком — до включения раздела (`budgets_enabled`, PR 2) их нет.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None

_TABLES = (
    "departments",
    "department_owners",
    "budget_articles",
    "budget_allocations",
    "purchases",
)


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


def _tenant_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id"],
        ["tenants.id"],
        name=op.f(f"fk_{table}_tenant_id_tenants"),
        ondelete="CASCADE",
    )


def _user_fk(table: str, column: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint([column], ["users.id"], name=op.f(f"fk_{table}_{column}_users"))


def _department_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["department_id"],
        ["departments.id"],
        name=op.f(f"fk_{table}_department_id_departments"),
    )


def _id_and_tenant() -> list[sa.Column[object]]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
    ]


def _money(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, sa.Numeric(precision=14, scale=2), nullable=nullable)


def _directory(table: str) -> None:
    """Справочник отеля: подразделения и статьи устроены одинаково."""
    op.create_table(
        table,
        *_id_and_tenant(),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_fk(table),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
        sa.UniqueConstraint("tenant_id", "name", name=op.f(f"uq_{table}_tenant_id_name")),
    )


def upgrade() -> None:
    op.add_column(
        "tenant_memberships", sa.Column("budget_access", sa.String(length=16), nullable=True)
    )
    _directory("departments")

    op.create_table(
        "department_owners",
        *_id_and_tenant(),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_fk("department_owners"),
        _user_fk("department_owners", "user_id"),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name=op.f("fk_department_owners_department_id_departments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_department_owners")),
        sa.UniqueConstraint(
            "department_id", "user_id", name=op.f("uq_department_owners_department_id")
        ),
    )
    op.create_index(op.f("ix_department_owners_user_id"), "department_owners", ["user_id"])

    _directory("budget_articles")

    op.create_table(
        "budget_allocations",
        *_id_and_tenant(),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        _money("amount"),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("transfer_id", sa.Uuid(), nullable=True),
        sa.Column("reason_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("created_by_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_fk("budget_allocations"),
        _department_fk("budget_allocations"),
        _user_fk("budget_allocations", "created_by_id"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_budget_allocations")),
        sa.CheckConstraint("amount <> 0", name=op.f("ck_budget_allocations_amount_not_zero")),
        sa.CheckConstraint(
            "(kind = 'transfer') = (transfer_id IS NOT NULL)",
            name=op.f("ck_budget_allocations_transfer_pair"),
        ),
    )
    op.create_index(
        op.f("ix_budget_allocations_department_id"),
        "budget_allocations",
        ["department_id", "period_start"],
    )

    op.create_table(
        "purchases",
        *_id_and_tenant(),
        sa.Column("memo_id", sa.Uuid(), nullable=True),
        sa.Column("memo_number", sa.String(length=24), nullable=True),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("article_id", sa.Uuid(), nullable=True),
        sa.Column("author_id", sa.Uuid(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=True),
        _money("amount"),
        sa.Column("description_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        _money("over_limit_by", nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_by_id", sa.Uuid(), nullable=True),
        _tenant_fk("purchases"),
        _department_fk("purchases"),
        _user_fk("purchases", "author_id"),
        _user_fk("purchases", "closed_by_id"),
        sa.ForeignKeyConstraint(
            ["memo_id"], ["memos.id"], name=op.f("fk_purchases_memo_id_memos"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["budget_articles.id"],
            name=op.f("fk_purchases_article_id_budget_articles"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_purchases")),
        sa.UniqueConstraint("memo_id", name=op.f("uq_purchases_memo_id")),
        sa.CheckConstraint("amount > 0", name=op.f("ck_purchases_amount_positive")),
    )
    op.create_index(
        op.f("ix_purchases_department_id"), "purchases", ["department_id", "period_start"]
    )

    for table in _TABLES:
        op.create_index(op.f(f"ix_{table}_tenant_id"), table, ["tenant_id"])
        _apply_tenant_rls(table)


def downgrade() -> None:
    # Политики, индексы и FK удаляются вместе с таблицами; порядок — от зависимых.
    for table in reversed(_TABLES):
        op.drop_table(table)
    op.drop_column("tenant_memberships", "budget_access")
