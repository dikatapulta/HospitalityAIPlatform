"""prearrival: анкета до заезда — ответы шифртекстом, квитанции, момент привязки гостя

Revision ID: 0151
Revises: 0148
Create Date: 2026-12-25

Spec 0104 §4 (issue #1554), модуль `prearrival`:

- `pre_registrations` — анкета брони, строка на приглашение (ключ — `invite_id`): все ответы одним
  шифртекстом, хэш содержимого с солью, есть ли в ней данные документа, число отправок, версия
  согласия, состояние. Шифртекст есть ровно у `submitted` — это держит CHECK;
- `pre_registration_receipts` — квитанция, только вставка: что стало с анкетой, почему и кто;
  доказательство подтверждения — шифртекстом. Ответов в ней нет;
- `arrival_invites.attached_at` — когда гость привязан к проживанию: сутки спустя анкета
  стирается.

Таблицы тенантные, RLS по канону 0002; обе уходят каскадом с приглашением. Триггер отвергает
правку квитанции и удаление, кроме каскада (`pg_trigger_depth() > 1`) — копия миграции 0147.
Новая колонка пуста, новых таблиц старый образ не видит — шаг обратно-совместим. Downgrade
удаляет таблицы: неперенесённые анкеты пропадут, гость назовёт то же у стойки.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0151"
down_revision = "0148"
branch_labels = None
depends_on = None

_INVITES = "arrival_invites"
_FORMS = "pre_registrations"
_RECEIPTS = "pre_registration_receipts"

_RECEIPT_GUARD = """
CREATE FUNCTION pre_registration_receipt_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' OR pg_trigger_depth() = 1 THEN
        RAISE EXCEPTION 'pre-registration receipts are insert-only'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN OLD;
END
$$
"""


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


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=16)


def _owned_by_invite(table: str) -> list[sa.ForeignKeyConstraint]:
    return [
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{table}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["invite_id"],
            [f"{_INVITES}.id"],
            name=op.f(f"fk_{table}_invite_id_{_INVITES}"),
            ondelete="CASCADE",
        ),
    ]


def upgrade() -> None:
    op.add_column(_INVITES, sa.Column("attached_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        _FORMS,
        sa.Column("invite_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column(
            "state",
            _enum("pre_registration_state", "submitted", "transferred", "discarded", "expired"),
            nullable=False,
        ),
        sa.Column("payload_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("has_document", sa.Boolean(), nullable=False),
        sa.Column("submissions", sa.Integer(), nullable=False),
        sa.Column("consent_version", sa.String(length=16), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(state = 'submitted') = (payload_ciphertext IS NOT NULL)",
            name=op.f(f"ck_{_FORMS}_only_submitted_has_answers"),
        ),
        *_owned_by_invite(_FORMS),
        sa.PrimaryKeyConstraint("invite_id", name=op.f(f"pk_{_FORMS}")),
    )
    op.create_table(
        _RECEIPTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("invite_id", sa.Uuid(), nullable=False),
        sa.Column(
            "outcome",
            _enum("pre_registration_outcome", "transferred", "discarded", "expired"),
            nullable=False,
        ),
        sa.Column(
            "expired_because",
            _enum("pre_registration_expiry", "booking_gone", "day_passed", "stay_attached"),
            nullable=True,
        ),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(outcome = 'expired') = (expired_because IS NOT NULL)"
            " AND (outcome = 'expired') = (actor_user_id IS NULL)",
            name=op.f(f"ck_{_RECEIPTS}_staff_or_expiry"),
        ),
        *_owned_by_invite(_RECEIPTS),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name=op.f(f"fk_{_RECEIPTS}_actor_user_id_users"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_RECEIPTS}")),
    )
    op.create_index(op.f(f"ix_{_RECEIPTS}_invite_id"), _RECEIPTS, ["invite_id"])
    for table in (_FORMS, _RECEIPTS):
        op.create_index(op.f(f"ix_{table}_tenant_id"), table, ["tenant_id"])
        _apply_tenant_rls(table)

    op.execute(_RECEIPT_GUARD)
    op.execute(
        f"CREATE TRIGGER pre_registration_receipt_guard BEFORE UPDATE OR DELETE"
        f" ON {_RECEIPTS} FOR EACH ROW EXECUTE FUNCTION pre_registration_receipt_guard()"
    )


def downgrade() -> None:
    # Политики, индексы и триггер удаляются вместе с таблицами.
    op.drop_table(_RECEIPTS)
    op.execute("DROP FUNCTION pre_registration_receipt_guard()")
    op.drop_table(_FORMS)
    op.drop_column(_INVITES, "attached_at")
