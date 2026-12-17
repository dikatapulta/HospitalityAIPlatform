"""продажи: сроки хранения, журнал выгрузок, передача дел

Revision ID: 0117
Revises: 0115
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
Downgrade удаляет строки передач без автора — иначе NOT NULL не вернуть; удаление —
через `_backfill_tenant_table` (канон 0002, #312): под RLS без обхода оно иначе удалило бы
ноль строк молча, и NOT NULL упал бы на оставшихся.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0117"
down_revision = "0115"
branch_labels = None
depends_on = None


def _backfill_tenant_table(sql: str) -> None:
    """CANONICAL копия из 0002: `row_security = off` — громкая ошибка вместо тихого
    «0 строк» под ролью без обхода RLS; `on` вернуть — прогон в одной транзакции."""
    op.execute("SET LOCAL row_security = off")
    op.execute(sql)
    op.execute("SET LOCAL row_security = on")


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
    _backfill_tenant_table("DELETE FROM sales_handovers WHERE by_user_id IS NULL")
    op.alter_column("sales_handovers", "by_user_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_column("sales_clients", "anonymized_at")
    op.drop_column("sales_inquiries", "anonymized_at")
