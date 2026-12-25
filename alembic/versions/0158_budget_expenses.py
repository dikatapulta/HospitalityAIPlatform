"""budgets: оплаты из учётной системы и сопоставление её названий

Revision ID: 0158
Revises: 0156
Create Date: 2026-12-25

Spec 0093 §3, §7 (issue #1317, PR 5 серии), модуль `budgets`:

- `expense_imports` — загрузка файла оплат: кто, когда, сколько строк было и добавилось;
- `expense_facts` — оплата: номер документа учёта и дата (UNIQUE с тенантом — повторная
  загрузка не удваивает), сумма со знаком, контрагент и назначение шифртекстом, названия
  подразделения и статьи из учёта снимком, `state` (`purchase` | `open` | `department` |
  `not_purchase`), привязка к закупке или подразделению и статье, кто решил в «Сверке»;
- `expense_name_maps` — название из учёта → подразделение или статья бюджета; пара «вид,
  название» уникальна у отеля.

RLS по канону 0002. Обратно-совместим: старый образ новых таблиц не видит и считает «Оплачено»
по завершённым закупкам, как до PR 5. Downgrade стирает загруженные оплаты и сопоставления:
после повторного обновления файл загружают снова, повтор строк не удваивает.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0158"
down_revision = "0156"
branch_labels = None
depends_on = None

_TABLES = ("expense_imports", "expense_facts", "expense_name_maps")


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


def _id_and_tenant() -> list[sa.Column[object]]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
    ]


def _fk(table: str, column: str, target: str, *, ondelete: str | None = None) -> sa.Constraint:
    return sa.ForeignKeyConstraint(
        [column], [f"{target}.id"], name=op.f(f"fk_{table}_{column}_{target}"), ondelete=ondelete
    )


def upgrade() -> None:
    op.create_table(
        "expense_imports",
        *_id_and_tenant(),
        sa.Column("uploaded_by_id", sa.Uuid(), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rows_in_file", sa.Integer(), nullable=False),
        sa.Column("rows_added", sa.Integer(), nullable=False),
        _fk("expense_imports", "tenant_id", "tenants", ondelete="CASCADE"),
        _fk("expense_imports", "uploaded_by_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expense_imports")),
    )
    op.create_table(
        "expense_facts",
        *_id_and_tenant(),
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("external_id", sa.String(length=64), nullable=False),
        sa.Column("paid_on", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2, asdecimal=True), nullable=False),
        sa.Column("counterparty_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("purpose_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("source_department", sa.String(length=200), nullable=False),
        sa.Column("source_article", sa.String(length=200), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("purchase_id", sa.Uuid(), nullable=True),
        sa.Column("department_id", sa.Uuid(), nullable=True),
        sa.Column("article_id", sa.Uuid(), nullable=True),
        sa.Column("resolved_by_id", sa.Uuid(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk("expense_facts", "tenant_id", "tenants", ondelete="CASCADE"),
        _fk("expense_facts", "import_id", "expense_imports"),
        _fk("expense_facts", "purchase_id", "purchases"),
        _fk("expense_facts", "department_id", "departments"),
        _fk("expense_facts", "article_id", "budget_articles"),
        _fk("expense_facts", "resolved_by_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expense_facts")),
        sa.UniqueConstraint(
            "tenant_id", "external_id", "paid_on", name=op.f("uq_expense_facts_tenant_id")
        ),
        sa.CheckConstraint("amount <> 0", name=op.f("ck_expense_facts_amount_not_zero")),
        sa.CheckConstraint(
            "(state = 'purchase') = (purchase_id IS NOT NULL)",
            name=op.f("ck_expense_facts_purchase_pair"),
        ),
        sa.CheckConstraint(
            "state NOT IN ('purchase', 'department') OR department_id IS NOT NULL",
            name=op.f("ck_expense_facts_counted_has_department"),
        ),
    )
    op.create_index(op.f("ix_expense_facts_purchase_id"), "expense_facts", ["purchase_id"])
    op.create_index(
        op.f("ix_expense_facts_department_id"), "expense_facts", ["department_id", "paid_on"]
    )
    op.create_table(
        "expense_name_maps",
        *_id_and_tenant(),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("source_name", sa.String(length=200), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=True),
        sa.Column("article_id", sa.Uuid(), nullable=True),
        sa.Column("created_by_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _fk("expense_name_maps", "tenant_id", "tenants", ondelete="CASCADE"),
        _fk("expense_name_maps", "department_id", "departments", ondelete="CASCADE"),
        _fk("expense_name_maps", "article_id", "budget_articles", ondelete="CASCADE"),
        _fk("expense_name_maps", "created_by_id", "users"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expense_name_maps")),
        sa.UniqueConstraint(
            "tenant_id", "kind", "source_name", name=op.f("uq_expense_name_maps_tenant_id")
        ),
        sa.CheckConstraint(
            "(kind = 'department') = (department_id IS NOT NULL)"
            " AND (kind = 'article') = (article_id IS NOT NULL)",
            name=op.f("ck_expense_name_maps_one_target"),
        ),
    )
    for table in _TABLES:
        op.create_index(op.f(f"ix_{table}_tenant_id"), table, ["tenant_id"])
        _apply_tenant_rls(table)


def downgrade() -> None:
    # Политики, индексы и FK удаляются вместе с таблицами; порядок — от зависимых.
    for table in reversed(_TABLES):
        op.drop_table(table)
