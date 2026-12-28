"""служебные записки: способ оплаты с порядком и отметки «Исполнено»

Revision ID: 0161
Revises: 0160
Create Date: 2026-12-28

Spec 0117 §5, §7, ADR-038 (issue #1883, PR 2а):

- `memos.form_ciphertext BYTEA NULL` — способ оплаты денежной записки и снимок порядка на день
  отправки (названия шагов подписи и шаги исполнения) шифртекстом; у остальных записок — NULL;
- `memos.execution_step VARCHAR(40) NULL` — ключ открытого шага исполнения: по нему записка стоит
  в «Ждут меня» бухгалтерии; не открыто или закончено — NULL;
- `memo_executions` — отметки исполнения, только вставка: «Исполнено», исправление номера, снятие
  отметки, снятие с исполнения. `seq` — место в истории записки: пропуск виден на карточке и в
  архиве. Номер документа, причина и доказательство — шифртекст, имя с должностью — снимок, как у
  `memo_signatures`.

Тенантная по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права роли приложения —
через ALTER DEFAULT PRIVILEGES миграции 0002. Удаляется вместе с запиской (FK CASCADE).

Схема обратно-совместима: новая таблица и колонки с NULL — старый образ их не читает и не пишет,
бэкфилла нет. Записки, отправленные с новыми частями содержимого, старый образ покажет «текст
изменён после отправки» (ADR-038, «Откат образа»). Downgrade удаляет таблицу и колонки: отметки
исполнения и способ пропадут, и такие записки перестанут сходиться с подписанным.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0161"
down_revision = "0160"
branch_labels = None
depends_on = None

_MEMOS = "memos"
_EXECUTIONS = "memo_executions"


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
    op.add_column(_MEMOS, sa.Column("form_ciphertext", sa.LargeBinary(), nullable=True))
    op.add_column(_MEMOS, sa.Column("execution_step", sa.String(length=40), nullable=True))
    op.create_table(
        _EXECUTIONS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("memo_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("step_key", sa.String(length=40), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("number_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("reason_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("method", sa.String(length=16), nullable=False),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("signer_name", sa.String(length=255), nullable=False),
        sa.Column("signer_job_title", sa.String(length=120), nullable=True),
        sa.Column("marked_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_EXECUTIONS}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["memo_id"],
            ["memos.id"],
            name=op.f(f"fk_{_EXECUTIONS}_memo_id_memos"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f(f"fk_{_EXECUTIONS}_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_EXECUTIONS}")),
        sa.UniqueConstraint("memo_id", "seq", name="uq_memo_executions_memo_id_seq"),
    )
    op.create_index(op.f(f"ix_{_EXECUTIONS}_tenant_id"), _EXECUTIONS, ["tenant_id"])
    op.create_index(op.f(f"ix_{_EXECUTIONS}_user_id"), _EXECUTIONS, ["user_id"])
    _apply_tenant_rls(_EXECUTIONS)


def downgrade() -> None:
    # Политика и индексы удаляются вместе с таблицей.
    op.drop_table(_EXECUTIONS)
    op.drop_column(_MEMOS, "execution_step")
    op.drop_column(_MEMOS, "form_ciphertext")
