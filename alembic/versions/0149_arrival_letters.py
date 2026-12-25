"""prearrival: письмо до заезда — попытки и момент письма, отчёт отказа, эпизод алерта, ключ отказов

Revision ID: 0149
Revises: 0148
Create Date: 2026-12-25

Spec 0101 §6 (issue #1553), модуль `prearrival`:

- `arrival_invites` — `message_attempts` (сколько раз письмо отправляли), `message_first_attempt_at`
  (от неё — два часа повторов), `message_at` (момент последнего состояния письма: дневной потолок
  и зависшее «отправляется»), `message_source_id` (отчёт заездов, по которому письма решили не
  слать: по следующему отчёту решение пересматривается);
- `prearrival_sync_state` — `letters_episode` (идущий алерт о письмах: потолок, отказы, ключ) и
  `letters_key_check` (HMAC-отпечаток ключа отказов от писем: ключ сменился — письма встают).

Состояния письма (`message_state`) — строка без CHECK в БД (миграция 0132), новые значения
миграции не требуют. Все колонки — без значения или с `server_default`: старый образ в окне
деплоя их не видит, шаг обратно-совместим. Downgrade снимает колонки: письма, которые ждали
повтора, повторены не будут.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0149"
down_revision = "0148"
branch_labels = None
depends_on = None

_INVITES = "arrival_invites"
_STATE = "prearrival_sync_state"


def upgrade() -> None:
    op.add_column(
        _INVITES,
        sa.Column("message_attempts", sa.SmallInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        _INVITES, sa.Column("message_first_attempt_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(_INVITES, sa.Column("message_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(_INVITES, sa.Column("message_source_id", sa.Uuid(), nullable=True))
    op.add_column(_STATE, sa.Column("letters_episode", sa.String(length=16), nullable=True))
    op.add_column(_STATE, sa.Column("letters_key_check", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column(_STATE, "letters_key_check")
    op.drop_column(_STATE, "letters_episode")
    op.drop_column(_INVITES, "message_source_id")
    op.drop_column(_INVITES, "message_at")
    op.drop_column(_INVITES, "message_first_attempt_at")
    op.drop_column(_INVITES, "message_attempts")
