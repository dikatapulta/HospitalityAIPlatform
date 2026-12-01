"""архив служебных записок: отметка хранителя и журнал выгрузок

Revision ID: 0088
Revises: 0085
Create Date: 2026-12-01

Spec 0088 §3, §5 (issue #1214), PR 2 серии:

- `tenant_memberships.memo_archive_keeper BOOLEAN NOT NULL DEFAULT false` — хранитель
  архива записок, ставит только суперадмин. Таблица — whitelist-исключение P-4 без RLS
  (миграция 0017). Бэкфилла нет: до кабинета (PR 3) хранителей не назначают.
- `memo_archive_exports` — журнал выгрузок: кто, месяц, границы месяца в UTC, число
  записок, SHA-256 файла, доказательство подтверждения шифртекстом. RLS по канону 0002.

Шаг обратно-совместим: старый образ таблицы не видит, колонку не читает и вставляет
членства без неё — поэтому её умолчание остаётся навсегда (довод миграции 0033).
Downgrade стирает журнал выгрузок и отметки хранителей.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0088"
down_revision = "0085"
branch_labels = None
depends_on = None

_TABLE = "memo_archive_exports"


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


def upgrade() -> None:
    op.add_column(
        "tenant_memberships",
        sa.Column("memo_archive_keeper", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("memo_count", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("exported_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_memo_archive_exports_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        # Без каскада: учётки гасятся, а не удаляются (ADR-008 §1) — довод миграции 0071.
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_memo_archive_exports_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memo_archive_exports")),
    )
    op.create_index(op.f("ix_memo_archive_exports_tenant_id"), _TABLE, ["tenant_id"])
    _apply_tenant_rls(_TABLE)


def downgrade() -> None:
    op.drop_table(_TABLE)
    op.drop_column("tenant_memberships", "memo_archive_keeper")
