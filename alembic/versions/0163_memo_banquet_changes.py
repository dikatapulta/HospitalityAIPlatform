"""служебные записки: банкет — кто изменил или отменил мероприятие

Revision ID: 0163
Revises: 0162
Create Date: 2026-12-29

Spec 0117 §6–§7 (issue #1902, PR 4б): `memo_banquet_changes` — «Изменить мероприятие» и «Отменить
мероприятие». Строка закрывает одну версию мероприятия: какую, что с ней сделали, кто, когда и чем
подтвердил, у отмены — причина. Причина и доказательство — шифртекст. Закрыть версию можно один раз
(UNIQUE `banquet_id`, `version`): двое разом второй замены не заведут.

Тенантная по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права роли приложения —
через ALTER DEFAULT PRIVILEGES миграции 0002. Строки уходят вместе с мероприятием (FK CASCADE).

Схема обратно-совместима: только новая таблица — старый образ её не читает и не пишет, бэкфилла нет.
Downgrade удаляет таблицу: отменённое мероприятие снова станет неотменённым, но записки его уже
отозваны и сняты с исполнения — платить по ним не по чему.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0163"
down_revision = "0162"
branch_labels = None
depends_on = None

_CHANGES = "memo_banquet_changes"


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
    op.create_table(
        _CHANGES,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("banquet_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.SmallInteger(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("reason_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("method", sa.String(length=16), nullable=False),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("signer_name", sa.String(length=255), nullable=False),
        sa.Column("signer_job_title", sa.String(length=120), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_CHANGES}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["banquet_id"],
            ["memo_banquets.id"],
            name=op.f(f"fk_{_CHANGES}_banquet_id_memo_banquets"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f(f"fk_{_CHANGES}_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_CHANGES}")),
        sa.UniqueConstraint(
            "banquet_id", "version", name="uq_memo_banquet_changes_banquet_id_version"
        ),
    )
    op.create_index(op.f(f"ix_{_CHANGES}_tenant_id"), _CHANGES, ["tenant_id"])
    _apply_tenant_rls(_CHANGES)


def downgrade() -> None:
    # Политика и индексы удаляются вместе с таблицей.
    op.drop_table(_CHANGES)
