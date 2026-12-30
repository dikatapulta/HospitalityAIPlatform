"""feedback: гость просит, чтобы к нему подошли

Revision ID: 0167
Revises: 0166
Create Date: 2026-12-31

Spec 0119 §3 (issue #1938): `complaints.wants_person`. Карточка жалобы нейтральная, и
ресепшену, которому дело закрыто, она должна сказать, что сделать: подойти к гостю или
позвать дежурного менеджера. До этой колонки просьба оседала только в срочности карточки.

Обратно-совместима: старый образ колонку не пишет — работает умолчание базы. Прежним делам
достаётся `false`: разделить «серьёзное» и «просит человека» задним числом нечем.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0167"
down_revision = "0166"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "complaints",
        sa.Column("wants_person", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("complaints", "wants_person")
