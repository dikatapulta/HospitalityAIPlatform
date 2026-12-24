"""передача смены: отметка «Подтянуть из Opera» в редакции

Revision ID: 0142
Revises: 0139
Create Date: 2026-12-24

Spec 0103 §7 (issue #1566): «Подтянуть из Opera» заполняет строки `pms` черновика суммами отчёта
оплат и отмечает в редакции, откуда они: `pms_business_date` — бизнес-дата отчёта Opera,
`pms_taken_at` — время снимка (UTC). Пусто — суммы Opera вписаны руками, вид бланка выбирает
человек; заполнено — вид ставит сервер (ADR-034 §3). Сумм, гостей и комнат в колонках нет — это
не ПД (docs/PII_REGISTRY.md не меняется). Таблица уже тенантная, RLS не меняется; триггер
замороженной редакции (0134) на добавление колонок не срабатывает.

Шаг обратно-совместим: старый образ новых колонок не читает, у прежних редакций — NULL.
Downgrade удаляет колонки: редакции, подтянутые из Opera, становятся ручными — суммы и
происхождение строк (`handover_lines.origin`) остаются.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0142"
down_revision = "0139"
branch_labels = None
depends_on = None

_TABLE = "handover_revisions"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("pms_business_date", sa.Date()))
    op.add_column(_TABLE, sa.Column("pms_taken_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column(_TABLE, "pms_taken_at")
    op.drop_column(_TABLE, "pms_business_date")
