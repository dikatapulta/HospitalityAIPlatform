"""mentor: Welcome-тренинг новичка — курс, фото, люди и прогресс

Revision ID: 0160
Revises: 0159
Create Date: 2026-12-28

Spec 0118 (issue #1886), PR 1:

- `mentor_welcome_courses` — курс отеля целиком (JSONB), номер редакции и «Показывать новым с …»;
- `mentor_welcome_images` — фото карточек и мест: имя из курса → файл узла;
- `mentor_welcome_people` — имя и фото человека на месте карточки «Люди»; правится без загрузки;
- `mentor_welcome_learners` — назначение, дорожки, начат, пройден; `mentor_welcome_steps` — шаг и
  карточка, где остановился; `mentor_welcome_attempts` — попытки теста; `mentor_welcome_tasks` —
  дела первой недели и подтверждение.

Поимённые данные работника (PII_REGISTRY): строка `users` удалена — прогресс уходит с ней (FK
CASCADE). Тенантные по канону 0002: RLS ENABLE + FORCE + политика `tenant_isolation`; права роли
приложения — через ALTER DEFAULT PRIVILEGES миграции 0002.

Схема обратно-совместима: новые таблицы, которых старый образ не читает; бэкфилла нет. Downgrade
удаляет таблицы: курс и прогресс пропадут, а файлы фото в хранилище останутся без ссылок.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0160"
down_revision = "0159"
branch_labels = None
depends_on = None

_COURSES = "mentor_welcome_courses"
_IMAGES = "mentor_welcome_images"
_PEOPLE = "mentor_welcome_people"
_LEARNERS = "mentor_welcome_learners"
_STEPS = "mentor_welcome_steps"
_ATTEMPTS = "mentor_welcome_attempts"
_TASKS = "mentor_welcome_tasks"


def _apply_tenant_rls(table_name: str) -> None:
    """КАНОН (копия из миграции 0002 — см. обоснование в её докстринге)."""
    op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY tenant_isolation ON {table_name}
        USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)
        WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)
        """
    )


def _foreign_key(table: str, column: str, target: str, ondelete: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column],
        [f"{target}.id"],
        name=op.f(f"fk_{table}_{column}_{target}"),
        ondelete=ondelete,
    )


def _create(table: str, *items: sa.schema.SchemaItem) -> None:
    """Таблица с `id`, `tenant_id` и каскадом от `tenants`; RLS — здесь же."""
    op.create_table(
        table,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        *items,
        _foreign_key(table, "tenant_id", "tenants", "CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
    )
    _apply_tenant_rls(table)


def _moment(name: str, *, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    _create(
        _COURSES,
        sa.Column("edition", sa.Integer(), nullable=False),
        sa.Column("document", postgresql.JSONB(), nullable=False),
        _moment("show_to_joined_since"),
        sa.Column("uploaded_by_user_id", sa.Uuid(), nullable=True),
        _moment("uploaded_at", nullable=False),
        _foreign_key(_COURSES, "uploaded_by_user_id", "users", "SET NULL"),
        sa.UniqueConstraint("tenant_id", name=op.f(f"uq_{_COURSES}_tenant_id")),
    )
    _create(
        _IMAGES,
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("source_sha256", sa.String(length=64), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=False),
        _foreign_key(_IMAGES, "file_id", "uploaded_files", "CASCADE"),
        sa.UniqueConstraint("tenant_id", "name", name=f"uq_{_IMAGES}_tenant_id_name"),
    )
    _create(
        _PEOPLE,
        sa.Column("step_key", sa.String(length=40), nullable=False),
        sa.Column("position", sa.String(length=120), nullable=False),
        sa.Column("full_name", sa.String(length=120), nullable=True),
        sa.Column("photo_file_id", sa.Uuid(), nullable=True),
        sa.Column("photo_source_sha256", sa.String(length=64), nullable=True),
        _moment("edited_at"),
        sa.CheckConstraint(
            "full_name IS NOT NULL OR photo_file_id IS NULL",
            name=op.f(f"ck_{_PEOPLE}_photo_has_name"),
        ),
        _foreign_key(_PEOPLE, "photo_file_id", "uploaded_files", "SET NULL"),
        sa.UniqueConstraint(
            "tenant_id",
            "step_key",
            "position",
            name=f"uq_{_PEOPLE}_tenant_id_step_key_position",
        ),
    )
    _create(
        _LEARNERS,
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("assigned", sa.Boolean(), nullable=True),
        sa.Column("tracks", postgresql.JSONB(), nullable=True),
        _moment("started_at"),
        _moment("passed_at"),
        _foreign_key(_LEARNERS, "user_id", "users", "CASCADE"),
        sa.UniqueConstraint("tenant_id", "user_id", name=f"uq_{_LEARNERS}_tenant_id_user_id"),
    )
    _create(
        _STEPS,
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("step_key", sa.String(length=40), nullable=False),
        sa.Column("card", sa.Integer(), nullable=False),
        sa.Column("step_digest", sa.String(length=64), nullable=False),
        _moment("completed_at"),
        _foreign_key(_STEPS, "user_id", "users", "CASCADE"),
        sa.UniqueConstraint(
            "tenant_id", "user_id", "step_key", name=f"uq_{_STEPS}_tenant_id_user_id_step_key"
        ),
    )
    _create(
        _ATTEMPTS,
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("questions_digest", sa.String(length=64), nullable=False),
        sa.Column("pass_percent", sa.Integer(), nullable=False),
        sa.Column("choices", postgresql.JSONB(), nullable=False),
        _moment("started_at", nullable=False),
        _moment("finished_at"),
        sa.Column("percent", sa.Integer(), nullable=True),
        sa.Column("passed", sa.Boolean(), nullable=True),
        sa.CheckConstraint(
            "(finished_at IS NULL) = (percent IS NULL)"
            " AND (finished_at IS NULL) = (passed IS NULL)",
            name=op.f(f"ck_{_ATTEMPTS}_result_only_when_finished"),
        ),
        _foreign_key(_ATTEMPTS, "user_id", "users", "CASCADE"),
    )
    op.create_index(
        f"uq_{_ATTEMPTS}_open",
        _ATTEMPTS,
        ["tenant_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("finished_at IS NULL"),
    )
    _create(
        _TASKS,
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("task_key", sa.String(length=40), nullable=False),
        _moment("done_at", nullable=False),
        _moment("confirmed_at"),
        sa.Column("confirmed_by_user_id", sa.Uuid(), nullable=True),
        _foreign_key(_TASKS, "user_id", "users", "CASCADE"),
        _foreign_key(_TASKS, "confirmed_by_user_id", "users", "SET NULL"),
        sa.UniqueConstraint(
            "tenant_id", "user_id", "task_key", name=f"uq_{_TASKS}_tenant_id_user_id_task_key"
        ),
    )
    for table in (_IMAGES, _PEOPLE, _LEARNERS, _STEPS, _ATTEMPTS, _TASKS):
        op.create_index(op.f(f"ix_{table}_tenant_id"), table, ["tenant_id"])
    for table in (_LEARNERS, _STEPS, _ATTEMPTS, _TASKS):
        op.create_index(op.f(f"ix_{table}_user_id"), table, ["user_id"])
    op.create_index(op.f(f"ix_{_IMAGES}_file_id"), _IMAGES, ["file_id"])
    op.create_index(op.f(f"ix_{_PEOPLE}_photo_file_id"), _PEOPLE, ["photo_file_id"])


def downgrade() -> None:
    # Политики и индексы удаляются вместе с таблицами.
    for table in (_TASKS, _ATTEMPTS, _STEPS, _LEARNERS, _PEOPLE, _IMAGES, _COURSES):
        op.drop_table(table)
