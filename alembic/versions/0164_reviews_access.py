"""ответы на отзывы площадок: доступ к разделу — отметка на членстве

Revision ID: 0164
Revises: 0163
Create Date: 2026-12-29

Spec 0111 §3–§4 (issue #1658, этап 1): `tenant_memberships.reviews_access BOOLEAN NOT NULL
DEFAULT false` — раздел «Ответы на отзывы» открыт сотруднику. Ставит менеджер отеля
(`platform/staff_reviews_access.py`); уровень и служба раздела не открывают.

`tenant_memberships` — whitelist-исключение P-4 без RLS (миграция 0017). Схема обратно-совместима:
старый образ колонку не читает, а вставляет членства без неё — умолчание в БД остаётся навсегда,
бэкфилла нет: доступ не предполагается. Downgrade удаляет колонку — отметки ставятся заново.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0164"
down_revision = "0163"
branch_labels = None
depends_on = None

_MEMBERSHIPS = "tenant_memberships"
_COLUMN = "reviews_access"


def upgrade() -> None:
    op.add_column(
        _MEMBERSHIPS,
        sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column(_MEMBERSHIPS, _COLUMN)
