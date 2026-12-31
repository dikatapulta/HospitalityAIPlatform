"""служебные записки: редакция с заголовком и вложениями, подтверждение утверждающего

Revision ID: 0170
Revises: 0169
Create Date: 2026-12-31

Spec 0095 §5.2 (issue #1957): доработка у любой служебной записки, а не только у «Возврата
депозита».

- `memo_revisions.title_ciphertext`, `attachment_ids` — заголовок и «Приложения» редакции по
  порядку; NULL — как в предыдущей редакции (так же читаются все прежние строки).
  `deposit_ciphertext` допускает NULL: поля возврата есть только у его записки.
- `memo_attachments.revision` — с какой редакции файл в записке (у прежних — 1);
  `staged_by_id` — кто приложил файл к ещё не сданной редакции: до сдачи он не часть записки.
  Место уникально внутри редакции, поэтому `uq_memo_attachments_memo_id_position` заменён
  частичным уникальным индексом.
- `memo_revision_approvals` — кому из утверждающих подтвердить редакцию, внесённую после его
  подписи, и его подтверждение. RLS — канон 0002; подтверждённую строку база не меняет и не
  удаляет — та же функция `memo_signature_guard`, что у листа подписей (0165).

Обратно-совместима: новых строк нет, пока у отеля выключен `memo_revisions_enabled`, старый образ
пишет `deposit_ciphertext` и вложения редакции 1, как раньше.

Downgrade удаляет записки, которых старый код не прочтёт: с редакцией без полей возврата, с
изменённым заголовком или вложениями, с запрошенным подтверждением и доработку записки другого
вида; затем — файлы, приложенные к несданной редакции (на томе они остаются, как у 0094).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0170"
down_revision = "0169"
branch_labels = None
depends_on = None

_APPROVALS = "memo_revision_approvals"
_ATTACHMENTS = "memo_attachments"
_PLACE = "uq_memo_attachments_memo_id_position"
_PLACE_IN_REVISION = "uq_memo_attachments_memo_id_revision_position"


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
    """Копия канона `0002_tenant_rls_canon._backfill_tenant_table` (#312): правка данных
    тенантной таблицы под FORCE RLS — громкий отказ вместо тихого `DELETE 0`."""
    op.execute("SET LOCAL row_security = off")
    op.execute(sql)
    op.execute("SET LOCAL row_security = on")


def upgrade() -> None:
    op.add_column("memo_revisions", sa.Column("title_ciphertext", sa.LargeBinary(), nullable=True))
    op.add_column("memo_revisions", sa.Column("attachment_ids", sa.ARRAY(sa.Uuid()), nullable=True))
    op.alter_column(
        "memo_revisions", "deposit_ciphertext", existing_type=sa.LargeBinary(), nullable=True
    )

    op.add_column(
        _ATTACHMENTS,
        sa.Column("revision", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
    )
    op.add_column(_ATTACHMENTS, sa.Column("staged_by_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_memo_attachments_staged_by_id_users"),
        _ATTACHMENTS,
        "users",
        ["staged_by_id"],
        ["id"],
    )
    op.create_index(op.f("ix_memo_attachments_staged_by_id"), _ATTACHMENTS, ["staged_by_id"])
    op.drop_constraint(_PLACE, _ATTACHMENTS, type_="unique")
    op.create_index(
        _PLACE_IN_REVISION,
        _ATTACHMENTS,
        ["memo_id", "revision", "position"],
        unique=True,
        postgresql_where=sa.text("staged_by_id IS NULL"),
    )

    op.create_table(
        _APPROVALS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("memo_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.SmallInteger(), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("method", sa.String(length=16), nullable=True),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("signed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("signer_name", sa.String(length=255), nullable=True),
        sa.Column("signer_job_title", sa.String(length=120), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_APPROVALS}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["memo_id"],
            ["memos.id"],
            name=op.f(f"fk_{_APPROVALS}_memo_id_memos"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f(f"fk_{_APPROVALS}_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_APPROVALS}")),
        sa.UniqueConstraint(
            "memo_id", "user_id", "revision", name="uq_memo_revision_approvals_memo_id_user_id"
        ),
    )
    for column in ("tenant_id", "memo_id", "user_id"):
        op.create_index(op.f(f"ix_{_APPROVALS}_{column}"), _APPROVALS, [column])
    _apply_tenant_rls(_APPROVALS)
    op.execute(
        f"CREATE TRIGGER memo_signature_guard BEFORE UPDATE OR DELETE ON {_APPROVALS}"
        " FOR EACH ROW EXECUTE FUNCTION memo_signature_guard()"
    )


def downgrade() -> None:
    _backfill_tenant_table(
        "DELETE FROM memos WHERE id IN (SELECT memo_id FROM memo_revisions"
        " WHERE deposit_ciphertext IS NULL OR title_ciphertext IS NOT NULL"
        " OR attachment_ids IS NOT NULL)"
        f" OR id IN (SELECT memo_id FROM {_APPROVALS})"
        " OR (status = 'revising' AND template_key IS DISTINCT FROM 'deposit_refund')"
    )
    _backfill_tenant_table(f"DELETE FROM {_ATTACHMENTS} WHERE staged_by_id IS NOT NULL")
    op.drop_table(_APPROVALS)
    op.drop_index(_PLACE_IN_REVISION, table_name=_ATTACHMENTS)
    op.create_unique_constraint(_PLACE, _ATTACHMENTS, ["memo_id", "position"])
    op.drop_index(op.f("ix_memo_attachments_staged_by_id"), table_name=_ATTACHMENTS)
    op.drop_constraint(
        op.f("fk_memo_attachments_staged_by_id_users"), _ATTACHMENTS, type_="foreignkey"
    )
    op.drop_column(_ATTACHMENTS, "staged_by_id")
    op.drop_column(_ATTACHMENTS, "revision")
    op.alter_column(
        "memo_revisions", "deposit_ciphertext", existing_type=sa.LargeBinary(), nullable=False
    )
    op.drop_column("memo_revisions", "attachment_ids")
    op.drop_column("memo_revisions", "title_ciphertext")
