"""продажи: почта отдела — лента переписки запроса и «Входящие без запроса»

Revision ID: 0119
Revises: 0117
Create Date: 2026-12-18

Заготовка: номер занят задачей #1516; 0118 — у #1514, `down_revision` правит тот, кто сливается вторым (spec 0098 §7, spec 0100 §3).
"""

from __future__ import annotations

revision = "0119"
down_revision = "0117"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
