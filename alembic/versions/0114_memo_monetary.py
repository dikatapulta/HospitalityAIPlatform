"""отметка «Денежная записка»: без вложения-основания такая записка не отправляется

Revision ID: 0114
Revises: 0113
Create Date: 2026-12-17

Spec 0077 §5.2 (issue #1593):

- `memos.monetary BOOLEAN NOT NULL DEFAULT false` — отметку ставит автор в черновике. Бэкфилла
  нет: у прежних записок отметки не было, отправленные требование не трогает. RLS таблицы —
  прежний (0071).

Шаг обратно-совместим: старый образ колонку не читает и вставляет записки без неё — поэтому
её умолчание остаётся навсегда (довод миграции 0033). Downgrade стирает отметки черновиков.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0114"
down_revision = "0113"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "memos",
        sa.Column("monetary", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("memos", "monetary")
