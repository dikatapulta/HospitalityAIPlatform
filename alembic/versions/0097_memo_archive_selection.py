"""memos: выгрузка архива за период — memo_archive_exports.selection, memo_ids

Revision ID: 0097
Revises: 0095
Create Date: 2026-12-10

Spec 0088 §3.1, §5 (issue #1396). Строка журнала выгрузок хранит выгрузку за период
с отбором: `selection` — даты отеля и отбор (служба автора, вид, статус), из них
пересчитывается подтверждаемое; `memo_ids` — какие записки вошли в файл: карточка
участника ищет себя в списке, отбор по службе автора на день выгрузки потом не повторить.

Схема обратно-совместима: колонки допускают NULL, у строк архива месяца они пусты, старый
образ их не пишет и не читает. `month` остаётся NOT NULL — у выгрузки это месяц её первой
даты: старый образ после отката покажет выгрузку строкой того месяца, а не упадёт на NULL.
Бэкфилла нет — выгрузок до этой миграции не было. Downgrade удаляет колонки: строки
выгрузок остаются строками своего месяца, теряется только отбор и список записок.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0097"
down_revision = "0095"
branch_labels = None
depends_on = None

_TABLE = "memo_archive_exports"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("selection", postgresql.JSONB(), nullable=True))
    op.add_column(_TABLE, sa.Column("memo_ids", postgresql.ARRAY(sa.Uuid()), nullable=True))


def downgrade() -> None:
    op.drop_column(_TABLE, "memo_ids")
    op.drop_column(_TABLE, "selection")
