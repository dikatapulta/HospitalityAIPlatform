"""продажи: сроки хранения, журнал выгрузок, передача дел

Revision ID: 0115
Revises: 0113
Create Date: 2026-12-17

Spec 0108 §3–§5 (issue #1603, задача Н-5 spec 0109):

- `sales_inquiries.anonymized_at`, `sales_clients.anonymized_at` — лента запроса и частный
  заказчик обезличены проходом сроков или «Стереть данные человека»: отметка держит повтор
  прохода (P-8) и говорит карточке, почему суть — «Обезличено по сроку хранения».
- `sales_handovers.by_user_id` — NULL допустим: запрос отпустил в «Без ответственного» проход
  «ничьих» дел, когда доступ менеджера сняли без «Передать дела».
- `staff_action_log.rows_count` — сколько строк выгружено (журнал выгрузок «Продаж»).

Таблицы уже тенантные с RLS (0002, 0106, 0113) — колонки политики не меняют. Шаг
обратно-совместим: старый образ новых колонок не видит, автоматических передач не пишет.
Downgrade удаляет строки передач без автора — иначе NOT NULL не вернуть.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0115"
down_revision = "0113"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sales_inquiries", sa.Column("anonymized_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "sales_clients", sa.Column("anonymized_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.alter_column("sales_handovers", "by_user_id", existing_type=sa.Uuid(), nullable=True)
    op.add_column("staff_action_log", sa.Column("rows_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("staff_action_log", "rows_count")
    op.execute("DELETE FROM sales_handovers WHERE by_user_id IS NULL")
    op.alter_column("sales_handovers", "by_user_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_column("sales_clients", "anonymized_at")
    op.drop_column("sales_inquiries", "anonymized_at")
