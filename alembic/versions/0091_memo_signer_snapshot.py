"""снимок имени и должности в подписи записки; «Изменено имя» в журнале изменений

Revision ID: 0091
Revises: 0090
Create Date: 2026-12-07

Issue #1335 (spec 0077 §5.1, spec 0041 §2.2): менеджер и суперадмин меняют имя учётки
в «Сотрудниках», а подписанная записка остаётся с именем и должностью на день подписи.

- `memo_signatures.signer_name VARCHAR(255) NULL`, `signer_job_title VARCHAR(120) NULL` —
  снимок `users.display_name` и `tenant_memberships.job_title` в момент подтверждения строки
  листа; NULL у имени — строка не подтверждена, показ берёт нынешнее имя. Бэкфилл —
  у подтверждённых строк (`signed_at` задан) нынешними именем и должностью: иначе первое же
  переименование переписало бы их. В хэш содержимого снимок не входит
  (`codec.content_parts`), доказательства подписей не меняются.
- `staff_action_log.subject_user_id` (FK `users`, ON DELETE SET NULL, как `actor_user_id`),
  `subject_name`, `subject_name_to VARCHAR(255) NULL` — чью учётку переименовали, было
  и стало; у остальных действий NULL. Бэкфилла нет: таких строк ещё не было.

Бэкфилл тенантной таблицы — канон `_backfill_tenant_table` (миграция 0002): без него под
ролью без обхода RLS `UPDATE 0` прошёл бы молча.

Шаг обратно-совместим для старого образа на время выката: колонки он не читает, а его
вставки получают NULL. Downgrade удаляет колонки — подписанные записки снова показывают
нынешние имена, строки «Изменено имя» в журнале теряют имена (действие старый образ
не знает).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0091"
down_revision = "0090"
branch_labels = None
depends_on = None


def _backfill_tenant_table(sql: str) -> None:
    """CANONICAL-копия `0002_tenant_rls_canon._backfill_tenant_table` (P-4, #312).

    `row_security = off` превращает тихий `UPDATE 0` в громкую ошибку для роли без обхода
    RLS; вернуть `on` обязательно — `alembic upgrade` держит все миграции в одной транзакции.
    """
    op.execute("SET LOCAL row_security = off")
    op.execute(sql)
    op.execute("SET LOCAL row_security = on")


def upgrade() -> None:
    op.add_column("memo_signatures", sa.Column("signer_name", sa.String(length=255), nullable=True))
    op.add_column(
        "memo_signatures", sa.Column("signer_job_title", sa.String(length=120), nullable=True)
    )
    _backfill_tenant_table(
        """
        UPDATE memo_signatures AS s
        SET signer_name = (SELECT u.display_name FROM users AS u WHERE u.id = s.user_id),
            signer_job_title = (
                SELECT m.job_title FROM tenant_memberships AS m
                WHERE m.user_id = s.user_id AND m.tenant_id = s.tenant_id
            )
        WHERE s.signed_at IS NOT NULL
        """
    )
    op.add_column("staff_action_log", sa.Column("subject_user_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_staff_action_log_subject_user_id_users"),
        "staff_action_log",
        "users",
        ["subject_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "staff_action_log", sa.Column("subject_name", sa.String(length=255), nullable=True)
    )
    op.add_column(
        "staff_action_log", sa.Column("subject_name_to", sa.String(length=255), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("staff_action_log", "subject_name_to")
    op.drop_column("staff_action_log", "subject_name")
    op.drop_constraint(
        op.f("fk_staff_action_log_subject_user_id_users"), "staff_action_log", type_="foreignkey"
    )
    op.drop_column("staff_action_log", "subject_user_id")
    op.drop_column("memo_signatures", "signer_job_title")
    op.drop_column("memo_signatures", "signer_name")
