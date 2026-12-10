"""отметка «Руководство» у членства: объяснение у руководства требует только руководство

Revision ID: 0096
Revises: 0095
Create Date: 2026-12-10

Spec 0077 §6, §8 (issue #1394):

- `tenant_memberships.memo_leadership BOOLEAN NOT NULL DEFAULT false` — отметка «Руководство»
  у старшего, ставит менеджер в «Сотрудниках». Таблица — whitelist-исключение P-4 без RLS
  (миграция 0017). Бэкфилла нет: отметку менеджер ставит руками.

Шаг обратно-совместим: старый образ колонку не читает и вставляет членства без неё — поэтому
её умолчание остаётся навсегда (довод миграции 0033). Downgrade стирает отметки.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0096"
down_revision = "0095"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_memberships",
        sa.Column("memo_leadership", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("tenant_memberships", "memo_leadership")
