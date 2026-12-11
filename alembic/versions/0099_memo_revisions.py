"""служебные записки: редакции записки о возврате депозита, доработка, примечания

Revision ID: 0099
Revises: 0098
Create Date: 2026-12-10

Spec 0095 §5, §7 (issue #1397, PR 3 серии; поправка слова основателя 10.12 — несколько
исполнителей, правит один, примечания):

- `memo_revisions` — редакция 2…: запись (каскад), номер (UNIQUE в записке), шифртексты текста,
  полей с расчётом, хэша и «Что исправить», кто правил и по чьему поручению, способ и
  доказательство подтверждения, снимок имени и должности правившего, время.
- `memo_revision_assignees` — исполнители доработки: кому, кем и когда поручена; открытое
  поручение — `closed_at` NULL. Строка остаётся после сдачи: исполнитель видит запись с поручения.
- `memo_revision_notes` — примечания к доработке шифртекстом.
- `memos.revision_assigned_by_id`, `revision_note_ciphertext`, `revision_assigned_at` — открытая
  доработка; `revision_editor_id`, `revision_locked_at` — замок «Взять на правку».
- `memo_signatures.revision SMALLINT NOT NULL DEFAULT 1` — номер редакции, которую подтвердила
  строка; у прежних строк — 1, как и было.

RLS новых таблиц — по канону 0002. Схема обратно-совместима: старый образ новых таблиц не видит,
колонки допускают NULL или имеют умолчание. Статус `revising` бывает только у записки о возврате
депозита, а её шаблон выключен флагом до экранов (PR 4) — бэкфилла нет.

Downgrade удаляет записки, у которых есть редакции или открытая доработка (листы и редакции —
каскадом): старый код проверял бы подписи редакции 2 по тексту редакции 1 и не знает статуса
`revising`. Затем — таблицы и колонки.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.schema import SchemaItem

revision = "0099"
down_revision = "0098"
branch_labels = None
depends_on = None

_REVISIONS = "memo_revisions"
_ASSIGNEES = "memo_revision_assignees"
_NOTES = "memo_revision_notes"
_MEMO_COLUMNS = (
    "revision_assigned_by_id",
    "revision_note_ciphertext",
    "revision_assigned_at",
    "revision_editor_id",
    "revision_locked_at",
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


def _backfill_tenant_table(sql: str) -> None:
    """Копия канона `0002_tenant_rls_canon._backfill_tenant_table` (#312): правка данных
    тенантной таблицы под FORCE RLS — громкий отказ вместо тихого `DELETE 0`."""
    op.execute("SET LOCAL row_security = off")
    op.execute(sql)
    op.execute("SET LOCAL row_security = on")


def _tenant_and_memo(table: str) -> list[SchemaItem]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("memo_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{table}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["memo_id"], ["memos.id"], name=op.f(f"fk_{table}_memo_id_memos"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
    ]


def _user_fk(table: str, column: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint([column], ["users.id"], name=op.f(f"fk_{table}_{column}_users"))


def upgrade() -> None:
    op.create_table(
        _REVISIONS,
        *_tenant_and_memo(_REVISIONS),
        sa.Column("number", sa.SmallInteger(), nullable=False),
        sa.Column("body_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("deposit_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("content_hash_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("editor_id", sa.Uuid(), nullable=False),
        sa.Column("assigned_by_id", sa.Uuid(), nullable=True),
        sa.Column("note_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("method", sa.String(length=16), nullable=False),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("editor_name", sa.String(length=255), nullable=False),
        sa.Column("editor_job_title", sa.String(length=120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _user_fk(_REVISIONS, "editor_id"),
        _user_fk(_REVISIONS, "assigned_by_id"),
        sa.UniqueConstraint("memo_id", "number", name="uq_memo_revisions_memo_id_number"),
    )
    op.create_index(op.f("ix_memo_revisions_tenant_id"), _REVISIONS, ["tenant_id"])
    op.create_index(op.f("ix_memo_revisions_memo_id"), _REVISIONS, ["memo_id"])
    op.create_index(op.f("ix_memo_revisions_editor_id"), _REVISIONS, ["editor_id"])
    _apply_tenant_rls(_REVISIONS)

    op.create_table(
        _ASSIGNEES,
        *_tenant_and_memo(_ASSIGNEES),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("assigned_by_id", sa.Uuid(), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        _user_fk(_ASSIGNEES, "user_id"),
        _user_fk(_ASSIGNEES, "assigned_by_id"),
    )
    op.create_index(op.f("ix_memo_revision_assignees_tenant_id"), _ASSIGNEES, ["tenant_id"])
    op.create_index(op.f("ix_memo_revision_assignees_memo_id"), _ASSIGNEES, ["memo_id"])
    op.create_index(op.f("ix_memo_revision_assignees_user_id"), _ASSIGNEES, ["user_id"])
    _apply_tenant_rls(_ASSIGNEES)

    op.create_table(
        _NOTES,
        *_tenant_and_memo(_NOTES),
        sa.Column("author_id", sa.Uuid(), nullable=False),
        sa.Column("note_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _user_fk(_NOTES, "author_id"),
    )
    op.create_index(op.f("ix_memo_revision_notes_tenant_id"), _NOTES, ["tenant_id"])
    op.create_index(op.f("ix_memo_revision_notes_memo_id"), _NOTES, ["memo_id"])
    _apply_tenant_rls(_NOTES)

    op.add_column("memos", sa.Column("revision_assigned_by_id", sa.Uuid(), nullable=True))
    op.add_column("memos", sa.Column("revision_note_ciphertext", sa.LargeBinary(), nullable=True))
    op.add_column(
        "memos", sa.Column("revision_assigned_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("memos", sa.Column("revision_editor_id", sa.Uuid(), nullable=True))
    op.add_column(
        "memos", sa.Column("revision_locked_at", sa.DateTime(timezone=True), nullable=True)
    )
    for column in ("revision_assigned_by_id", "revision_editor_id"):
        op.create_foreign_key(op.f(f"fk_memos_{column}_users"), "memos", "users", [column], ["id"])
    op.add_column(
        "memo_signatures",
        sa.Column("revision", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
    )


def downgrade() -> None:
    _backfill_tenant_table(
        "DELETE FROM memos WHERE status = 'revising' OR id IN (SELECT memo_id FROM memo_revisions)"
    )
    op.drop_column("memo_signatures", "revision")
    for column in ("revision_assigned_by_id", "revision_editor_id"):
        op.drop_constraint(op.f(f"fk_memos_{column}_users"), "memos", type_="foreignkey")
    for column in _MEMO_COLUMNS:
        op.drop_column("memos", column)
    op.drop_table(_NOTES)
    op.drop_table(_ASSIGNEES)
    op.drop_table(_REVISIONS)
