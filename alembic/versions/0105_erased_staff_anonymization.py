"""стёртая учётка: когда стёрта и удержание имён на заявке со спором

Revision ID: 0105
Revises: 0104
Create Date: 2026-12-16

Spec 0105 (issue #964): проход ретеншна обезличивает стёртую учётку через срок отеля.

- `users.erased_at TIMESTAMPTZ NULL` — когда учётку стёрли (spec 0044 §5); от него считается срок.
  У уже стёртых — `updated_at`: после стирания строку учётки не правят, а `users` — платформенная
  таблица без RLS, канон `_backfill_tenant_table` ей не нужен.
- `service_requests.staff_names_hold_until TIMESTAMPTZ NULL` — пока в будущем, проход не трогает
  имена сотрудников на заявке (открытый спор с гостем, рунбук subject-requests-staff §7). Колонка
  без умолчания и без данных — правки данных тенантной таблицы нет.

Downgrade снимает обе колонки: дата стирания и удержания теряются, старый код их не читает.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0105"
down_revision = "0104"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("erased_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE users SET erased_at = updated_at WHERE status = 'erased'")
    op.add_column(
        "service_requests",
        sa.Column("staff_names_hold_until", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("service_requests", "staff_names_hold_until")
    op.drop_column("users", "erased_at")
