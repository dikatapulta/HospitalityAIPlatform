"""tenant_memberships.job_title — должность сотрудника для печатной записки

Revision ID: 0087
Revises: 0085
Create Date: 2026-12-01

Spec 0077 §5.1, issue #1225: на печатном листе служебной записки «Кому», «От» и
«Согласующие» стоят с должностью. Пишет менеджер в «Сотрудниках»; пусто — на листе
уровень и службы, как до этой миграции.

- `job_title VARCHAR(120) NULL` — таблица — whitelist-исключение P-4 без RLS
  (миграция 0017). Новое персональное данное работника — строка PII_REGISTRY.
- Бэкфилла и умолчания нет: NULL — «должность не указана».

Шаг обратно-совместим: старый образ колонку не читает и вставляет членства без неё.
Downgrade удаляет колонку — должности теряются, лист печатает уровень и службы.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0087"
down_revision = "0085"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_memberships", sa.Column("job_title", sa.String(length=120), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("tenant_memberships", "job_title")
