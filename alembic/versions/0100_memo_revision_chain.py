"""служебные записки: доработка цепочкой — порядок исполнителей и «Что исправить» каждому

Revision ID: 0100
Revises: 0099
Create Date: 2026-12-11

Spec 0095 §5, §7 (issue #1397, PR 3б серии; слово основателя 11.12 — «Цепочкой, вместо
«замка»»):

- `memo_revision_assignees.position SMALLINT NOT NULL DEFAULT 1` — очередь исполнителя в
  цепочке доработки (1, 2, …);
- `memo_revision_assignees.note_ciphertext BYTEA NULL` — его «Что исправить» шифртекстом;
- `memo_revision_assignees.done_at`, `revision` — когда он передал дальше или сдал и какую
  редакцию; `done_at` без `revision` — его пропустил поручивший.

Право правки по-прежнему держат `memos.revision_editor_id` и `revision_locked_at` (0099), но
теперь это тот, чья очередь в цепочке, и с какого времени, а не взявший «на правку».
`memos.revision_note_ciphertext` (одно «Что исправить» на поручение) код больше не пишет:
колонка остаётся до следующей миграции, чтобы старый образ в окне деплоя (`alembic upgrade`
идёт до пересоздания контейнеров) читал записки без ошибки — expand/contract. Умолчание
`position` по той же причине остаётся: старый образ вставляет исполнителя без очереди.

Открытая доработка прежнего вида (замок, одно «Что исправить» на всех) цепочкой не станет —
у исполнителей нет ни очереди, ни своего задания. Upgrade забирает её, как «Забрать
доработку» поручившим: записка снова на подписи у того же шага, исполнители видят её
по-прежнему, сданные редакции остаются. Downgrade поступает так же с открытой цепочкой: старый
код читает «Что исправить» из записи и считает открытыми всех исполнителей, в том числе
сдавших. Затем — колонки. Правка данных тенантных таблиц — канон `_backfill_tenant_table`
(0002, #312).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0100"
down_revision = "0099"
branch_labels = None
depends_on = None

_ASSIGNEES = "memo_revision_assignees"
_COLUMNS = ("position", "note_ciphertext", "done_at", "revision")

# «Забрать доработку» для всех открытых разом: как `revision_tasks.recall_revision`.
_RECALL_OPEN_TASKS = (
    "UPDATE memos SET status = 'signing', revision_assigned_by_id = NULL,"
    " revision_note_ciphertext = NULL, revision_assigned_at = NULL,"
    " revision_editor_id = NULL, revision_locked_at = NULL, updated_at = now()"
    " WHERE status = 'revising'",
    f"UPDATE {_ASSIGNEES} SET closed_at = now() WHERE closed_at IS NULL",
)


def _backfill_tenant_table(sql: str) -> None:
    """Копия канона `0002_tenant_rls_canon._backfill_tenant_table` (#312): правка данных
    тенантной таблицы под FORCE RLS — громкий отказ вместо тихого `UPDATE 0`."""
    op.execute("SET LOCAL row_security = off")
    op.execute(sql)
    op.execute("SET LOCAL row_security = on")


def upgrade() -> None:
    for sql in _RECALL_OPEN_TASKS:
        _backfill_tenant_table(sql)
    op.add_column(
        _ASSIGNEES,
        sa.Column("position", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
    )
    op.add_column(_ASSIGNEES, sa.Column("note_ciphertext", sa.LargeBinary(), nullable=True))
    op.add_column(_ASSIGNEES, sa.Column("done_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(_ASSIGNEES, sa.Column("revision", sa.SmallInteger(), nullable=True))


def downgrade() -> None:
    for sql in _RECALL_OPEN_TASKS:
        _backfill_tenant_table(sql)
    for column in reversed(_COLUMNS):
        op.drop_column(_ASSIGNEES, column)
