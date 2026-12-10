"""memos: «Напомнить» и утреннее уведомление — memos.reminded_at, memo_digest_days

Revision ID: 0095
Revises: 0094
Create Date: 2026-12-09

Spec 0077 §14.3–§14.4 (issue #1381). `memos.reminded_at` — время последнего «Напомнить»:
раз в день отеля на шаг записки, проверка под блокировкой строки. `memo_digest_days` —
сутки отеля, за которые утреннее уведомление «Вас ждут N записок» уже ушло: строка на
отель, пишется после отправки.

Тенантная по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права
роли приложения — через ALTER DEFAULT PRIVILEGES миграции 0002.

Схема обратно-совместима: колонка допускает NULL, старый образ её не пишет и не читает;
новую таблицу старый образ не трогает. Бэкфилла нет — напоминаний и рассылок до этой
миграции не было. Downgrade удаляет колонку и таблицу: теряются только отметки «уже
напоминали сегодня» и «утро уже разослано» — в худшем случае сотрудник получит
напоминание или утреннее уведомление второй раз за день.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0095"
down_revision = "0094"
branch_labels = None
depends_on = None

_TABLE = "memo_digest_days"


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
    op.add_column("memos", sa.Column("reminded_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        _TABLE,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_TABLE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f(f"pk_{_TABLE}")),
    )
    _apply_tenant_rls(_TABLE)


def downgrade() -> None:
    # Политика удаляется вместе с таблицей.
    op.drop_table(_TABLE)
    op.drop_column("memos", "reminded_at")
