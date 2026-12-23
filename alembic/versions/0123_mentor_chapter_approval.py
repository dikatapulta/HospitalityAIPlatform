"""mentor: утверждение главы кодекса — признак у статей индекса

Revision ID: 0123
Revises: 0122
Create Date: 2026-12-23

Spec 0110 §3.2 (issue #1612): `mentor_codex_articles.chapter_approved` — у главы статьи есть
строка «Утверждена: <дата>, <должность>». Признак строки, а не итог: утверждена ли глава,
решает модуль вместе с шапкой «Статус:» (`CodexApproval`) — редакция без единой строки
«Утверждена:» ведёт себя по шапке, как до глав (spec 0072 §6).

Данных колонка не меняет: в загруженных кодексах строк «Утверждена:» под заголовком главы
нет — разбор до этого шага отклонял их как «текст вне статьи», поэтому `false` верен для
каждой прежней статьи без бэкфилла. Таблица тенантная, RLS-политика (миграция 0043)
колонку покрывает как есть.

Шаг обратно-совместим: старый образ колонку не пишет (server_default) и не читает. Downgrade
удаляет колонку: после отката ниже 0123 главы снова не утверждаются, а редакция со строками
«Утверждена:» не разбирается старым образом. server_default остаётся и после upgrade: старый
образ статьи пишет без колонки.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0123"
down_revision = "0122"
branch_labels = None
depends_on = None

_ARTICLES = "mentor_codex_articles"


def upgrade() -> None:
    op.add_column(
        _ARTICLES,
        sa.Column("chapter_approved", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column(_ARTICLES, "chapter_approved")
