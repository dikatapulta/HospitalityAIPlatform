"""продажи: роли сделки, реквизиты, замещения, «Проверено в PMS» (заготовка номера)

Revision ID: 0113
Revises: 0111
Create Date: 2026-12-17

Spec 0098 §3–§5, spec 0108 §3–§4 (issue #1599). Заготовка: номер миграции занят веткой,
содержимое — следующим коммитом.
"""

from __future__ import annotations

revision = "0113"
down_revision = "0111"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
