"""staff_sessions: когда человек последний раз действовал в кабинете

Revision ID: 0154
Revises: 0151
Create Date: 2026-12-25

Spec 0114 §8 (issue #1617): телефон напоминает об «Уроке дня» только тому, кто сегодня сам
открывал кабинет. `last_used_at` этого не говорит — у запомненной сессии его двигает и фоновый
опрос оставленной открытой вкладки.

- `staff_sessions.last_acted_at` — вход и действия человека, без фоновых чтений. Прежние строки —
  NULL: по ним неизвестно, чьим было последнее обращение, и первое же действие заполнит.

Шаг обратно-совместим: колонка пуста, старый образ её не читает и не пишет. Блокировка таблицы —
мгновенная (колонка без умолчания строк не переписывает). Downgrade теряет только эту отметку.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0154"
down_revision = "0151"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "staff_sessions", sa.Column("last_acted_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("staff_sessions", "last_acted_at")
