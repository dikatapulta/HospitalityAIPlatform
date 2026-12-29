"""служебные записки: банкет — мероприятие, его три записки и версии стандартов

Revision ID: 0162
Revises: 0161
Create Date: 2026-12-29

Spec 0117 §6–§7, ADR-038 (issue #1897, PR 4а):

- `memo_banquet_standards` — версии трёх стандартов отеля: нормы, ставки, доля снабжения и от чего
  она (`rules`), кто предложил, кто и когда утвердил. Доказательство утверждения — шифртекст;
  версия без `approved_at` в расчёт не идёт;
- `memo_banquets` — мероприятие, введённое один раз: название шифртекстом, начало, зал, гости, сумма
  для снабжения и способ его оплаты. `sales_event_id` пуст до раздела «Продажи, залы» (spec 0099);
- `memo_banquet_memos` — какая записка на каком месте мероприятия.

Все три тенантные по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права роли
приложения — через ALTER DEFAULT PRIVILEGES миграции 0002. Связь уходит вместе с запиской
(FK CASCADE), мероприятие без записок удаляет проход ретеншна.

Схема обратно-совместима: только новые таблицы — старый образ их не читает и не пишет, бэкфилла
нет. Downgrade удаляет таблицы: мероприятия и стандарты пропадут, а отправленные записки банкета
сойдутся с подписанным и без них — числа и версия стандарта лежат в самой записке.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0162"
down_revision = "0161"
branch_labels = None
depends_on = None

_STANDARDS = "memo_banquet_standards"
_BANQUETS = "memo_banquets"
_LINKS = "memo_banquet_memos"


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


def _tenant_key(table_name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id"],
        ["tenants.id"],
        name=op.f(f"fk_{table_name}_tenant_id_tenants"),
        ondelete="CASCADE",
    )


def upgrade() -> None:
    op.create_table(
        _STANDARDS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("rules", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("proposed_by_id", sa.Uuid(), nullable=False),
        sa.Column("proposed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by_id", sa.Uuid(), nullable=True),
        sa.Column("approver_job_title", sa.String(length=120), nullable=True),
        sa.Column("method", sa.String(length=16), nullable=True),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=True),
        _tenant_key(_STANDARDS),
        sa.ForeignKeyConstraint(
            ["proposed_by_id"], ["users.id"], name=op.f(f"fk_{_STANDARDS}_proposed_by_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_id"], ["users.id"], name=op.f(f"fk_{_STANDARDS}_approved_by_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_STANDARDS}")),
        sa.UniqueConstraint(
            "tenant_id", "kind", "version", name="uq_memo_banquet_standards_tenant_id_kind_version"
        ),
    )
    op.create_index(op.f(f"ix_{_STANDARDS}_tenant_id"), _STANDARDS, ["tenant_id"])
    _apply_tenant_rls(_STANDARDS)

    op.create_table(
        _BANQUETS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("author_id", sa.Uuid(), nullable=False),
        sa.Column("title_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("hall", sa.String(length=80), nullable=False),
        sa.Column("guests", sa.Integer(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("amount_base", sa.String(length=16), nullable=False),
        sa.Column("supply_method", sa.String(length=16), nullable=False),
        sa.Column("version", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("sales_event_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_key(_BANQUETS),
        sa.ForeignKeyConstraint(
            ["author_id"], ["users.id"], name=op.f(f"fk_{_BANQUETS}_author_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_BANQUETS}")),
    )
    op.create_index(op.f(f"ix_{_BANQUETS}_tenant_id"), _BANQUETS, ["tenant_id"])
    op.create_index(op.f(f"ix_{_BANQUETS}_starts_at"), _BANQUETS, ["starts_at"])
    _apply_tenant_rls(_BANQUETS)

    op.create_table(
        _LINKS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("banquet_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.SmallInteger(), nullable=False),
        sa.Column("place", sa.SmallInteger(), nullable=False),
        sa.Column("memo_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_key(_LINKS),
        sa.ForeignKeyConstraint(
            ["banquet_id"],
            ["memo_banquets.id"],
            name=op.f(f"fk_{_LINKS}_banquet_id_memo_banquets"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["memo_id"],
            ["memos.id"],
            name=op.f(f"fk_{_LINKS}_memo_id_memos"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_LINKS}")),
        sa.UniqueConstraint("memo_id", name="uq_memo_banquet_memos_memo_id"),
    )
    op.create_index(op.f(f"ix_{_LINKS}_tenant_id"), _LINKS, ["tenant_id"])
    op.create_index(op.f(f"ix_{_LINKS}_banquet_id"), _LINKS, ["banquet_id"])
    _apply_tenant_rls(_LINKS)


def downgrade() -> None:
    # Политики и индексы удаляются вместе с таблицами.
    op.drop_table(_LINKS)
    op.drop_table(_BANQUETS)
    op.drop_table(_STANDARDS)
