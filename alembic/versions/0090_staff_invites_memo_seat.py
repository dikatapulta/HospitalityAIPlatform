"""приглашение сотрудника: должность и этап подписи записок

Revision ID: 0090
Revises: 0089
Create Date: 2026-12-07

Issue #1328 (spec 0077 §3.0, §5.1): должность и этап подписи менеджер задаёт прямо в
приглашении, при принятии они переходят на членство — без второго прохода после входа.

- `staff_invites.job_title VARCHAR(120) NULL` — должность, как `tenant_memberships.job_title`
  (миграция 0087); PII, при принятии переносится и в приглашении стирается.
- `staff_invites.memo_stage SMALLINT NULL`, `memo_stage_required BOOLEAN NOT NULL DEFAULT
  false` — как у членства (миграция 0089). Таблица — whitelist-исключение P-4 без RLS
  (миграция 0017).

Шаг обратно-совместим для старого образа на время выката: колонки он не читает, а его
вставка получает NULL и умолчание БД. Downgrade удаляет колонки — непринятые приглашения
теряют должность и этап, сами приглашения живы.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0090"
down_revision = "0089"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("staff_invites", sa.Column("job_title", sa.String(length=120), nullable=True))
    op.add_column("staff_invites", sa.Column("memo_stage", sa.SmallInteger(), nullable=True))
    op.add_column(
        "staff_invites",
        sa.Column("memo_stage_required", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("staff_invites", "memo_stage_required")
    op.drop_column("staff_invites", "memo_stage")
    op.drop_column("staff_invites", "job_title")
