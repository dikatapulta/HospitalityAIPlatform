"""передача смены: подписи в своей сессии — состав смены в редакции и подписи редакции

Revision ID: 0147
Revises: 0146
Create Date: 2026-12-24

Spec 0103 §3, §6 (issue #1564):

- `handover_revisions.roster` — состав смены, объявленный при фиксации: id сдающих и принимающих
  по строкам бланка; NULL — подписей в программе у редакции нет (флаг отеля выключен). Колонка
  входит в замороженную редакцию: её правку отвергает триггер миграции 0134;
- `handover_signatures` — подписи редакции, только вставка: сторона (`out` | `in`), подписант,
  снимок имени и должности, способ, доказательство и замечание шифртекстом, хэш подписанного,
  в чьей сессии поставлена. Один человек — одна подпись под редакцией.

Таблица тенантная, RLS по канону 0002. Триггер отвергает правку подписи, вставку под
незамороженную редакцию и удаление, кроме каскада (`pg_trigger_depth() > 1`: отель удаляется
целиком, оффбординг #1191). Новая колонка пуста, новая таблица старому образу не видна — шаг
обратно-совместим; downgrade удаляет таблицу, функцию триггера и колонку.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0147"
down_revision = "0146"
branch_labels = None
depends_on = None

_REVISIONS = "handover_revisions"
_SIGNATURES = "handover_signatures"

_SIGNATURE_GUARD = """
CREATE FUNCTION handover_signature_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' OR (TG_OP = 'DELETE' AND pg_trigger_depth() = 1) THEN
        RAISE EXCEPTION 'handover signatures are insert-only'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM handover_revisions
        WHERE id = NEW.revision_id AND frozen_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'only a frozen handover revision is signed'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END
$$
"""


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


def _user(column: str) -> list[sa.Column[object] | sa.ForeignKeyConstraint]:
    return [
        sa.Column(column, sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            [column], ["users.id"], name=op.f(f"fk_{_SIGNATURES}_{column}_users")
        ),
    ]


def upgrade() -> None:
    op.add_column(_REVISIONS, sa.Column("roster", JSONB(), nullable=True))

    op.create_table(
        _SIGNATURES,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column(
            "side",
            sa.Enum("out", "in", name="handover_signature_side", native_enum=False, length=16),
            nullable=False,
        ),
        *_user("signer_user_id"),
        sa.Column("signer_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column(
            "method",
            sa.Enum(
                "passkey",
                "password",
                name="handover_signature_method",
                native_enum=False,
                length=16,
            ),
            nullable=False,
        ),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("remark_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        *_user("session_user_id"),
        sa.Column("signed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_SIGNATURES}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["revision_id"],
            [f"{_REVISIONS}.id"],
            name=op.f(f"fk_{_SIGNATURES}_revision_id_{_REVISIONS}"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_SIGNATURES}")),
        sa.UniqueConstraint(
            "revision_id", "signer_user_id", name="uq_handover_signatures_revision_id_signer"
        ),
    )
    op.create_index(op.f(f"ix_{_SIGNATURES}_tenant_id"), _SIGNATURES, ["tenant_id"])
    op.create_index(op.f(f"ix_{_SIGNATURES}_revision_id"), _SIGNATURES, ["revision_id"])
    _apply_tenant_rls(_SIGNATURES)

    op.execute(_SIGNATURE_GUARD)
    op.execute(
        f"CREATE TRIGGER handover_signature_guard BEFORE INSERT OR UPDATE OR DELETE"
        f" ON {_SIGNATURES} FOR EACH ROW EXECUTE FUNCTION handover_signature_guard()"
    )


def downgrade() -> None:
    # Политика, индексы и триггер удаляются вместе с таблицей; функция — отдельно.
    op.drop_table(_SIGNATURES)
    op.execute("DROP FUNCTION handover_signature_guard()")
    # Колонка замороженной редакции: триггер 0134 отверг бы UPDATE, но не DDL.
    op.drop_column(_REVISIONS, "roster")
