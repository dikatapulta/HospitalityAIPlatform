"""вложения служебных записок

Revision ID: 0094
Revises: 0093
Create Date: 2026-12-09

Spec 0077 §5.2, §8 (issue #1369), PR 9а серии: `memo_attachments` — вложение записки:
запись (FK `memos`, ON DELETE CASCADE), место в «Приложениях» (1…5, уникально в записке),
`file_id` строки `uploaded_files` назначения `memo_attachment` — без FK, как у фото
требования (`memo_demands.file_id`): файл удаляется раньше строки, и строка без файла
доживает до повтора ретеншна. Имя файла — шифртекст канона `field_encryption`, размер,
время. RLS по канону 0002.

Шаг обратно-совместим: старый образ таблицу не видит; файлов в ней нет, пока экраны
прикрепления (PR 9в) не выкачены и флаг `memo_attachments_enabled` не включён.
Downgrade стирает строки вложений; их файлы (`uploaded_files`, назначение `memo_attachment`)
остаются на томе без строки модуля.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0094"
down_revision = "0093"
branch_labels = None
depends_on = None

_TABLE = "memo_attachments"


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
        _TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("memo_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=False),
        sa.Column("name_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_memo_attachments_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["memo_id"],
            ["memos.id"],
            name=op.f("fk_memo_attachments_memo_id_memos"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memo_attachments")),
        sa.UniqueConstraint("memo_id", "position", name="uq_memo_attachments_memo_id_position"),
        sa.UniqueConstraint("file_id", name=op.f("uq_memo_attachments_file_id")),
    )
    op.create_index(op.f("ix_memo_attachments_tenant_id"), _TABLE, ["tenant_id"])
    op.create_index(op.f("ix_memo_attachments_memo_id"), _TABLE, ["memo_id"])
    _apply_tenant_rls(_TABLE)


def downgrade() -> None:
    op.drop_table(_TABLE)
