"""служебные записки: подпись по этапам

Revision ID: 0089
Revises: 0088
Create Date: 2026-12-03

Spec 0077 §3 (issue #1278, PR #1280): записка идёт по этапам подписи — по возрастанию
номера этапа, который менеджер ставит сотруднику в «Сотрудниках».

- `tenant_memberships.memo_stage SMALLINT NULL` — номер этапа (1–9), NULL — сотрудник
  получателем не бывает; `memo_stage_required BOOLEAN NOT NULL DEFAULT false` — сам
  добавляется в записки. Таблица — whitelist-исключение P-4 без RLS (миграция 0017).
- `memos.addressee_id` — NULL допустим: у записки адресата больше нет (у объяснительной
  остаётся); `memos.current_stage SMALLINT NULL` — этап, на котором записка стоит.
- `memo_signatures.stage SMALLINT NULL` — этап получателя на момент отправки.
- `memo_questions` — вопрос получателя и ответ автора, шифртексты. RLS по канону 0002.
- Проверочные записки вида `memo` удаляются (решение окна, founder-review PR #1280): ход
  прежних — подписанты все сразу и решение адресата — с новым несовместим, а на копии
  отеля записок нет. Объяснительные не трогаются. Лист и просмотры уходят каскадом.

Шаг обратно-совместим для старого образа на время выката: колонки и таблицу он не читает,
`decision_comment_ciphertext` остаётся (новый код её не пишет). Downgrade удаляет записки
нового хода (у них нет адресата), колонки и таблицу.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0089"
down_revision = "0088"
branch_labels = None
depends_on = None

_QUESTIONS = "memo_questions"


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
    op.add_column("tenant_memberships", sa.Column("memo_stage", sa.SmallInteger(), nullable=True))
    op.add_column(
        "tenant_memberships",
        sa.Column("memo_stage_required", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    _backfill_tenant_table("DELETE FROM memos WHERE kind = 'memo'")
    op.alter_column("memos", "addressee_id", existing_type=sa.Uuid(), nullable=True)
    op.add_column("memos", sa.Column("current_stage", sa.SmallInteger(), nullable=True))
    op.add_column("memo_signatures", sa.Column("stage", sa.SmallInteger(), nullable=True))
    op.create_table(
        _QUESTIONS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("memo_id", sa.Uuid(), nullable=False),
        sa.Column("asked_by_id", sa.Uuid(), nullable=False),
        sa.Column("question_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("asked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("answer_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_memo_questions_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["memo_id"],
            ["memos.id"],
            name=op.f("fk_memo_questions_memo_id_memos"),
            ondelete="CASCADE",
        ),
        # Без каскада: учётки гасятся, а не удаляются (ADR-008 §1) — довод миграции 0071.
        sa.ForeignKeyConstraint(
            ["asked_by_id"], ["users.id"], name=op.f("fk_memo_questions_asked_by_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memo_questions")),
    )
    op.create_index(op.f("ix_memo_questions_tenant_id"), _QUESTIONS, ["tenant_id"])
    op.create_index(op.f("ix_memo_questions_memo_id"), _QUESTIONS, ["memo_id"])
    _apply_tenant_rls(_QUESTIONS)


def downgrade() -> None:
    op.drop_table(_QUESTIONS)
    # Записки нового хода старый образ не прочтёт: у них нет адресата.
    _backfill_tenant_table("DELETE FROM memos WHERE kind = 'memo' AND addressee_id IS NULL")
    op.drop_column("memo_signatures", "stage")
    op.drop_column("memos", "current_stage")
    op.alter_column("memos", "addressee_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_column("tenant_memberships", "memo_stage_required")
    op.drop_column("tenant_memberships", "memo_stage")
