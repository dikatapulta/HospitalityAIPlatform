"""feedback: дело о жалобе гостя, заявки и фото при нём

Revision ID: 0166
Revises: 0165
Create Date: 2026-12-30

Spec 0119 §4 (issue #1937), PR 1 серии:

- `complaints` — дело: слова гостя, причина, тяжесть, меры, итог и ответ гостя. Состояние —
  у карточки-заявки `card_request_id` (`origin = 'complaint'`, без FK: граница модулей).
  Номер сквозной в отеле, повтор отправки держит уникальный `(tenant_id, client_key)`;
- `complaint_requests` — заявки при деле (без FK на заявку, по тому же доводу);
- `complaint_photos` — фото при деле; FK на файл узла каскадом, как у `request_photos`.

RLS по канону 0002. Обратно-совместима: старый образ новых таблиц не видит. Мешают ему
только данные — карточки `origin = 'complaint'` (рунбук deploy.md, строка #1937).
Downgrade стирает дела целиком.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0166"
down_revision = "0165"
branch_labels = None
depends_on = None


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


def _tenant_fk(table_name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id"],
        ["tenants.id"],
        name=op.f(f"fk_{table_name}_tenant_id_tenants"),
        ondelete="CASCADE",
    )


def _complaint_fk(table_name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["complaint_id"],
        ["complaints.id"],
        name=op.f(f"fk_{table_name}_complaint_id_complaints"),
        ondelete="CASCADE",
    )


def _create_complaints() -> None:
    op.create_table(
        "complaints",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("client_key", sa.String(length=64), nullable=False),
        sa.Column(
            "appended_keys",
            postgresql.ARRAY(sa.String(length=64)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("gist", sa.Text(), nullable=True),
        sa.Column("translation_ru", sa.Text(), nullable=True),
        sa.Column("language", sa.String(length=2), nullable=True),
        sa.Column("room_number", sa.String(length=20), nullable=True),
        sa.Column("room_confirmed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("place_key", sa.String(length=32), nullable=True),
        sa.Column("category_id", sa.Uuid(), nullable=True),
        sa.Column("cause", sa.String(length=16), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("stay_id", sa.Uuid(), nullable=True),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("card_request_id", sa.Uuid(), nullable=False),
        sa.Column("card_created", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("card_urgent", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("replaced_card_id", sa.Uuid(), nullable=True),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("measures", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("guest_answer", sa.String(length=16), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("created_by_display_name", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(guest_answer IS NULL) = (answered_at IS NULL)",
            name=op.f("ck_complaints_answer_with_its_time"),
        ),
        _tenant_fk("complaints"),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name=op.f("fk_complaints_created_by_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_complaints")),
        sa.UniqueConstraint("card_request_id", name=op.f("uq_complaints_card_request_id")),
        sa.UniqueConstraint("tenant_id", "number", name=op.f("uq_complaints_tenant_id_number")),
        sa.UniqueConstraint(
            "tenant_id", "client_key", name=op.f("uq_complaints_tenant_id_client_key")
        ),
    )
    for column in ("tenant_id", "stay_id", "conversation_id", "created_at"):
        op.create_index(op.f(f"ix_complaints_{column}"), "complaints", [column])


def _create_complaint_requests() -> None:
    op.create_table(
        "complaint_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("complaint_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_fk("complaint_requests"),
        _complaint_fk("complaint_requests"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_complaint_requests")),
        sa.UniqueConstraint(
            "complaint_id", "request_id", name=op.f("uq_complaint_requests_complaint_request")
        ),
    )
    for column in ("tenant_id", "request_id"):
        op.create_index(op.f(f"ix_complaint_requests_{column}"), "complaint_requests", [column])


def _create_complaint_photos() -> None:
    op.create_table(
        "complaint_photos",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("complaint_id", sa.Uuid(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        _tenant_fk("complaint_photos"),
        _complaint_fk("complaint_photos"),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["uploaded_files.id"],
            name=op.f("fk_complaint_photos_file_id_uploaded_files"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_complaint_photos")),
        sa.UniqueConstraint(
            "complaint_id", "file_id", name=op.f("uq_complaint_photos_complaint_file")
        ),
    )
    for column in ("tenant_id", "file_id"):
        op.create_index(op.f(f"ix_complaint_photos_{column}"), "complaint_photos", [column])


def upgrade() -> None:
    _create_complaints()
    _create_complaint_requests()
    _create_complaint_photos()
    for table_name in ("complaints", "complaint_requests", "complaint_photos"):
        _apply_tenant_rls(table_name)


def downgrade() -> None:
    # Политики, индексы и FK удаляются вместе с таблицами.
    op.drop_table("complaint_photos")
    op.drop_table("complaint_requests")
    op.drop_table("complaints")
