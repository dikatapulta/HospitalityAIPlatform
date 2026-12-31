"""feedback: контакт гостя в жалобе с формы без кода

Revision ID: 0169
Revises: 0168
Create Date: 2026-12-31

Spec 0119 §4, §6 (issue #1940): `complaints.contact` — телефон, почта или комната, которые гость
сам оставил в форме `/c/{отель}/{место}`, чтобы ему ответили. Необязателен; живёт срок слов
гостя (90 дней) и обнуляется вместе с ними.

Обратно-совместима: старый образ колонку не пишет и не читает, прежним делам достаётся NULL.
Согласие формы — строкой `consent_records`, своей колонки у дела нет.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0169"
down_revision = "0168"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("complaints", sa.Column("contact", sa.String(length=200), nullable=True))


def downgrade() -> None:
    op.drop_column("complaints", "contact")
