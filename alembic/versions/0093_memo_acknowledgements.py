"""служебные записки: «На ознакомление» — лист ознакомления

Revision ID: 0093
Revises: 0091
Create Date: 2026-12-09

Spec 0077 §13 (issue #1371): записку направляют на ознакомление любым сотрудникам отеля —
без подписи, с отметкой «Ознакомлен(а)».

- `memos.ack_service_keys VARCHAR(63)[] NOT NULL DEFAULT '{}'`, `ack_user_ids UUID[] NOT NULL
  DEFAULT '{}'` — выбор черновика как есть (службы раскрываются в людей отправкой);
  `ack_reminded_at` — последнее «Напомнить» автора.
- `memo_acknowledgements` — лист ознакомления: запись (каскад), сотрудник, способ, доказательство
  (шифртекст), время отметки, снимок имени и должности; UNIQUE `(memo_id, user_id)`. RLS по
  канону 0002.
- Статус `issued` — новое значение VARCHAR `memos.status`, CHECK на колонке нет — без DDL.

Шаг обратно-совместим для старого образа на время выката: колонки и таблицу он не читает,
его вставки получают умолчания. Downgrade удаляет таблицу и колонки; записки `issued` удаляются —
их статуса старый образ не знает (флаг `memo_acknowledgements_enabled` выключен по умолчанию,
и без него таких записок нет). Записка с ознакомлением, закрытая подписью, остаётся — старый
образ покажет её «текст изменён»: хэш содержимого считался с частями `ack:`.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0093"
down_revision = "0091"
branch_labels = None
depends_on = None

_ACKS = "memo_acknowledgements"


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
    """CANONICAL (копия из миграции 0002 — см. обоснование в её докстринге)."""
    op.execute("SET LOCAL row_security = off")
    op.execute(sql)
    op.execute("SET LOCAL row_security = on")


def upgrade() -> None:
    op.add_column(
        "memos",
        sa.Column(
            "ack_service_keys",
            postgresql.ARRAY(sa.String(length=63)),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.add_column(
        "memos",
        sa.Column(
            "ack_user_ids",
            postgresql.ARRAY(sa.Uuid()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.add_column("memos", sa.Column("ack_reminded_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        _ACKS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("memo_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("method", sa.String(length=16), nullable=True),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("signer_name", sa.String(length=255), nullable=True),
        sa.Column("signer_job_title", sa.String(length=120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_memo_acknowledgements_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["memo_id"],
            ["memos.id"],
            name=op.f("fk_memo_acknowledgements_memo_id_memos"),
            ondelete="CASCADE",
        ),
        # Без каскада: учётки гасятся, а не удаляются (ADR-008 §1) — довод миграции 0071.
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_memo_acknowledgements_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memo_acknowledgements")),
        sa.UniqueConstraint("memo_id", "user_id", name="uq_memo_acknowledgements_memo_id_user_id"),
    )
    op.create_index(op.f("ix_memo_acknowledgements_tenant_id"), _ACKS, ["tenant_id"])
    op.create_index(op.f("ix_memo_acknowledgements_memo_id"), _ACKS, ["memo_id"])
    op.create_index(op.f("ix_memo_acknowledgements_user_id"), _ACKS, ["user_id"])
    _apply_tenant_rls(_ACKS)


def downgrade() -> None:
    op.drop_table(_ACKS)
    _backfill_tenant_table("DELETE FROM memos WHERE status = 'issued'")
    op.drop_column("memos", "ack_reminded_at")
    op.drop_column("memos", "ack_user_ids")
    op.drop_column("memos", "ack_service_keys")
