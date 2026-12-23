"""передача смены: касса — передачи, редакции, строки (заготовка номера)

Revision ID: 0125
Revises: 0122
Create Date: 2026-12-23

Spec 0103 §3 (issue #1561). Заготовка: номер занят этим окном, таблицы — следующим коммитом.
"""

from __future__ import annotations

revision = "0125"
down_revision = "0122"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
