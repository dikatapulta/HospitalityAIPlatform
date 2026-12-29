"""членство: когда учётку стёрли только в этом отеле

Revision ID: 0129
Revises: 0127
Create Date: 2026-12-23

Issue #162, ревизия ADR-008 23.12.2026: «Стереть учётку» у сотрудника, у которого есть действующее
членство в другом отеле, стирает его только в этом отеле — учётку и чужое членство не трогает.

- `tenant_memberships.erased_at TIMESTAMPTZ NULL` — когда членство стёрто: строка пропадает из
  «Сотрудников» этого отеля, от этого момента проход ретеншна считает срок отеля (spec 0105 §2.2).
  Стёртых так до этого шага не было — заполнять нечего. `tenant_memberships` — платформенная
  таблица без RLS (ADR-008 §6), канон `_backfill_tenant_table` ей не нужен.

Downgrade снимает колонку: старый код её не читает, а стёртое в одном отеле членство остаётся
отозванным и для старого кода выглядит как отключение в этом отеле.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0129"
down_revision = "0127"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_memberships", sa.Column("erased_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("tenant_memberships", "erased_at")
