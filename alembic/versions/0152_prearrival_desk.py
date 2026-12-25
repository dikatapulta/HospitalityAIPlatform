"""анкета до заезда у ресепшена: отметка «Просмотрено» и номер брони в журнале изменений

Revision ID: 0152
Revises: 0151
Create Date: 2026-12-25

Spec 0104 §5 (issue #1555):

- `pre_registrations.reviewed_at` — ресепшен нажал «Просмотрено» у анкеты без данных документа;
  ответы не стираются, новая отправка гостя отметку снимает;
- `staff_action_log.booking_ref` — чью анкету открывали («Показаны данные документа»): номер
  брони снимком, как комната у строк заселения (spec 0041 §2.1).

Таблицы уже тенантные с RLS (0151, 0030) — колонки политики не меняют. Обе NULL-допустимы: шаг
обратно-совместим, старый образ новых колонок не видит. Downgrade их удаляет.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0152"
down_revision = "0151"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pre_registrations", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("staff_action_log", sa.Column("booking_ref", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("staff_action_log", "booking_ref")
    op.drop_column("pre_registrations", "reviewed_at")
