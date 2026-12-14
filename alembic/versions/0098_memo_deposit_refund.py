"""служебные записки: шаблон «Возврат депозита» — поля, решение ГМ, два шага у одного человека

Revision ID: 0098
Revises: 0097
Create Date: 2026-12-10

Spec 0095 §3, §4, §7 (issue #1397, PR 2 серии):

- `memos.deposit_ciphertext BYTEA NULL` — поля и расчёт записки о возврате депозита
  шифртекстом (дата мероприятия, дата отмены, сумма предоплаты, правило и суммы); у других
  записок — NULL.
- `memo_signatures.decision VARCHAR(16) NULL` — вариант решения ГМ (`by_rules`,
  `no_retention`, `other`); у остальных строк — NULL.
- UNIQUE листа `(memo_id, user_id, role)` → `(memo_id, user_id, role, stage)` с
  `NULLS NOT DISTINCT` (Postgres 15+, у нас 16): один человек может стоять на двух шагах
  шаблона (главбух проверяет и принимает на исполнение) — две строки с разным этапом, а строка
  автора (этап NULL) по-прежнему одна (ревью PR #1403).

Схема обратно-совместима: колонки допускают NULL, старый образ их не пишет и не читает, а
ограничение стало мягче — его строки (у получателя один этап) проходят. Бэкфилла нет — таких
записок до этой миграции не было.

Downgrade удаляет записки шаблона `deposit_refund` целиком (листы — каскадом): без полей и
решения их подписанное содержимое не сходится, а строка одного человека на двух шагах не
пройдёт прежнее ограничение. Затем — прежнее ограничение и удаление колонок.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0098"
down_revision = "0097"
branch_labels = None
depends_on = None

_SIGNATURES = "memo_signatures"
_OLD_UNIQUE = "uq_memo_signatures_memo_id_user_id_role"
_NEW_UNIQUE = "uq_memo_signatures_memo_id_user_id_role_stage"


def _backfill_tenant_table(sql: str) -> None:
    """Копия канона `0002_tenant_rls_canon._backfill_tenant_table` (#312): правка данных
    тенантной таблицы под FORCE RLS — громкий отказ вместо тихого `DELETE 0`."""
    op.execute("SET LOCAL row_security = off")
    op.execute(sql)
    op.execute("SET LOCAL row_security = on")


def upgrade() -> None:
    op.add_column("memos", sa.Column("deposit_ciphertext", sa.LargeBinary(), nullable=True))
    op.add_column(_SIGNATURES, sa.Column("decision", sa.String(length=16), nullable=True))
    op.drop_constraint(_OLD_UNIQUE, _SIGNATURES, type_="unique")
    op.create_unique_constraint(
        _NEW_UNIQUE,
        _SIGNATURES,
        ["memo_id", "user_id", "role", "stage"],
        postgresql_nulls_not_distinct=True,
    )


def downgrade() -> None:
    _backfill_tenant_table("DELETE FROM memos WHERE template_key = 'deposit_refund'")
    op.drop_constraint(_NEW_UNIQUE, _SIGNATURES, type_="unique")
    op.create_unique_constraint(_OLD_UNIQUE, _SIGNATURES, ["memo_id", "user_id", "role"])
    op.drop_column(_SIGNATURES, "decision")
    op.drop_column("memos", "deposit_ciphertext")
