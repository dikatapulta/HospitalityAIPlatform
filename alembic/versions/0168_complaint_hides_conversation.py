"""feedback: диалог с жалобой закрыт ресепшену

Revision ID: 0168
Revises: 0167
Create Date: 2026-12-31

Spec 0119 §3 (issue #1939): `complaints.hides_conversation`. «Диалоги» читает и ресепшен, а
жалуются и на него. Причина у дела одна, а сообщений в нём несколько: «горничная нагрубила»
после «украли кошелёк» причину не меняет, и по одной причине диалог остался бы открыт.

Обратно-совместима: старый образ колонку не пишет — работает умолчание базы. Прежним делам
достаётся `false`: чтение и без метки закрывает диалог дела о сотруднике или о ресепшене.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0168"
down_revision = "0167"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "complaints",
        sa.Column("hides_conversation", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("complaints", "hides_conversation")
