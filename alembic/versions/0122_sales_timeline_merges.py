"""продажи: записи общения, журнал смен статуса, журнал объединений

Revision ID: 0122
Revises: 0121
Create Date: 2026-12-18

Spec 0098 §7 (issue #1602, Н-4):

- `sales_notes` — «Записать»: звонок, встреча, показ — когда, с кем, о чём, что обещали
  (тексты — шифртекст), ссылка на задачу-обещание.
- `sales_status_changes` — смена статуса запроса строкой ленты: у запроса хранится только
  нынешний статус. Прежние смены не восстанавливаются — журнал начинается с этого шага.
- `sales_merges` — объединение дублей запросов и клиентов: что осталось, что ушло, сколько
  строк каждой таблицы перенесено.

Все три тенантные, RLS по канону 0002. Новые таблицы, старый образ их не видит — шаг
обратно-совместим; downgrade удаляет таблицы вместе с политиками и индексами.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import SchemaItem

revision = "0122"
down_revision = "0121"
branch_labels = None
depends_on = None

_NOTES = "sales_notes"
_STATUSES = "sales_status_changes"
_MERGES = "sales_merges"
_INQUIRY_STATUSES = (
    "new",
    "in_work",
    "waiting_client",
    "confirmed",
    "closed",
    "lost",
    "transferred",
)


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


def _utc(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _enum(name: str, type_name: str, *values: str) -> sa.Column[object]:
    return sa.Column(
        name, sa.Enum(*values, name=type_name, native_enum=False, length=16), nullable=False
    )


def _tenant(table: str) -> list[SchemaItem]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{table}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
    ]


def _ref(
    table: str, column: str, parent: str, *, ondelete: str | None, nullable: bool = True
) -> list[SchemaItem]:
    return [
        sa.Column(column, sa.Uuid(), nullable=nullable),
        sa.ForeignKeyConstraint(
            [column],
            [f"{parent}.id"],
            name=op.f(f"fk_{table}_{column}_{parent}"),
            ondelete=ondelete,
        ),
    ]


def _user(table: str, column: str, *, nullable: bool = True) -> list[SchemaItem]:
    return _ref(table, column, "users", ondelete=None, nullable=nullable)


def _indexes(table: str, *columns: str) -> None:
    for column in ("tenant_id", *columns):
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column])
    _apply_tenant_rls(table)


def upgrade() -> None:
    op.create_table(
        _NOTES,
        *_tenant(_NOTES),
        *_ref(_NOTES, "inquiry_id", "sales_inquiries", ondelete="CASCADE", nullable=False),
        _enum("kind", "sales_note_kind", "call", "meeting", "showing"),
        _utc("happened_at"),
        *_ref(_NOTES, "contact_id", "sales_contacts", ondelete="SET NULL"),
        sa.Column("with_whom_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("about_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("promise_ciphertext", sa.LargeBinary(), nullable=True),
        *_ref(_NOTES, "promise_task_id", "sales_tasks", ondelete="SET NULL"),
        *_user(_NOTES, "created_by_user_id", nullable=False),
        *_user(_NOTES, "on_behalf_of_user_id"),
        _utc("created_at"),
        _utc("anonymized_at", nullable=True),
    )
    _indexes(_NOTES, "inquiry_id", "contact_id")
    op.create_table(
        _STATUSES,
        *_tenant(_STATUSES),
        *_ref(_STATUSES, "inquiry_id", "sales_inquiries", ondelete="CASCADE", nullable=False),
        _enum("from_status", "sales_inquiry_status", *_INQUIRY_STATUSES),
        _enum("to_status", "sales_inquiry_status", *_INQUIRY_STATUSES),
        sa.Column("lost_reason", sa.String(length=32), nullable=True),
        *_user(_STATUSES, "by_user_id"),
        *_user(_STATUSES, "on_behalf_of_user_id"),
        _utc("changed_at"),
    )
    _indexes(_STATUSES, "inquiry_id")
    op.create_table(
        _MERGES,
        *_tenant(_MERGES),
        _enum("kind", "sales_merge_kind", "inquiry", "client"),
        *_ref(_MERGES, "kept_inquiry_id", "sales_inquiries", ondelete="CASCADE"),
        *_ref(_MERGES, "merged_inquiry_id", "sales_inquiries", ondelete="CASCADE"),
        *_ref(_MERGES, "kept_client_id", "sales_clients", ondelete="CASCADE"),
        sa.Column("merged_client_id", sa.Uuid(), nullable=True),
        sa.Column(
            "moved",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        *_user(_MERGES, "by_user_id", nullable=False),
        *_user(_MERGES, "on_behalf_of_user_id"),
        _utc("created_at"),
        sa.CheckConstraint(
            "(kind = 'inquiry') = (kept_inquiry_id IS NOT NULL AND merged_inquiry_id IS NOT NULL)",
            name=op.f(f"ck_{_MERGES}_inquiry_merge_has_inquiries"),
        ),
        sa.CheckConstraint(
            "(kind = 'client') = (kept_client_id IS NOT NULL AND merged_client_id IS NOT NULL)",
            name=op.f(f"ck_{_MERGES}_client_merge_has_clients"),
        ),
    )
    _indexes(_MERGES, "kept_inquiry_id", "merged_inquiry_id", "kept_client_id")


def downgrade() -> None:
    # Политики и индексы удаляются вместе с таблицами.
    op.drop_table(_MERGES)
    op.drop_table(_STATUSES)
    op.drop_table(_NOTES)
