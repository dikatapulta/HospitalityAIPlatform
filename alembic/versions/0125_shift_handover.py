"""передача смены: касса — передачи, редакции, строки; замороженное не меняется

Revision ID: 0125
Revises: 0122
Create Date: 2026-12-23

Spec 0103 §3–§4, ADR-034 (issue #1561):

- `shift_handovers` — передача смены: местная дата начала смены и ключ смены из конфига отеля,
  пара уникальна в отеле; состояние `draft` → `frozen` → `closed` | `paper`;
- `handover_revisions` — редакция: номер, вид бланка, тексты шифртекстом, итог проверок,
  `content_sha256` при фиксации; незамороженная у передачи одна (частичный уникальный индекс);
- `handover_lines` — строки редакции, суммы `NUMERIC(14,2)`.

Все три тенантные, RLS по канону 0002. Подписанное не меняется (ADR-034 §2): триггеры
отвергают правку и удаление замороженной редакции, вставку, правку и удаление её строк
и удаление передачи, у которой есть замороженная редакция.
Удаление пропускается только каскадом (`pg_trigger_depth() > 1` — его ведёт триггер внешнего
ключа): отель удаляется целиком (оффбординг #1191), и этого требует проверка изоляции.
Новые таблицы, старый образ их не видит — шаг обратно-совместим; downgrade удаляет таблицы
вместе с политиками и индексами, затем функции триггеров.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.schema import SchemaItem

revision = "0125"
down_revision = "0122"
branch_labels = None
depends_on = None

_HANDOVERS = "shift_handovers"
_REVISIONS = "handover_revisions"
_LINES = "handover_lines"

_REVISION_GUARD = """
CREATE FUNCTION handover_revision_frozen_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.frozen_at IS NOT NULL AND (TG_OP = 'UPDATE' OR pg_trigger_depth() = 1) THEN
        RAISE EXCEPTION 'frozen handover revision is immutable'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$
"""
_HANDOVER_GUARD = """
CREATE FUNCTION shift_handover_frozen_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF pg_trigger_depth() = 1 AND EXISTS (
        SELECT 1 FROM handover_revisions
        WHERE handover_id = OLD.id AND frozen_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'handover with a frozen revision is not deleted'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN OLD;
END
$$
"""
_LINE_GUARD = """
CREATE FUNCTION handover_line_frozen_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'DELETE' AND EXISTS (
        SELECT 1 FROM handover_revisions
        WHERE id = NEW.revision_id AND frozen_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'lines of a frozen handover revision are immutable'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF TG_OP <> 'INSERT' AND (TG_OP = 'UPDATE' OR pg_trigger_depth() = 1) AND EXISTS (
        SELECT 1 FROM handover_revisions
        WHERE id = OLD.revision_id AND frozen_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'lines of a frozen handover revision are immutable'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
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


def _utc(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _enum(name: str, type_name: str, *values: str) -> sa.Column[object]:
    return sa.Column(
        name, sa.Enum(*values, name=type_name, native_enum=False, length=16), nullable=False
    )


def _money(name: str) -> sa.Column[object]:
    return sa.Column(name, sa.Numeric(precision=14, scale=2), nullable=True)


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


def _ref(table: str, column: str, parent: str, *, nullable: bool) -> list[SchemaItem]:
    return [
        sa.Column(column, sa.Uuid(), nullable=nullable),
        sa.ForeignKeyConstraint(
            [column],
            [f"{parent}.id"],
            name=op.f(f"fk_{table}_{column}_{parent}"),
            ondelete="CASCADE" if parent != "users" else None,
        ),
    ]


def upgrade() -> None:
    op.create_table(
        _HANDOVERS,
        *_tenant(_HANDOVERS),
        sa.Column("shift_date", sa.Date(), nullable=False),
        sa.Column("shift_key", sa.String(length=16), nullable=False),
        _enum("status", "shift_handover_status", "draft", "frozen", "closed", "paper"),
        *_ref(_HANDOVERS, "created_by_user_id", "users", nullable=False),
        _utc("created_at"),
        *_ref(_HANDOVERS, "closed_by_user_id", "users", nullable=True),
        _utc("closed_at", nullable=True),
        sa.UniqueConstraint(
            "tenant_id", "shift_date", "shift_key", name="uq_shift_handovers_tenant_id_shift"
        ),
    )
    op.create_index(op.f(f"ix_{_HANDOVERS}_tenant_id"), _HANDOVERS, ["tenant_id"])
    _apply_tenant_rls(_HANDOVERS)

    op.create_table(
        _REVISIONS,
        *_tenant(_REVISIONS),
        *_ref(_REVISIONS, "handover_id", _HANDOVERS, nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        _enum("kind", "handover_sheet_kind", "match", "mismatch"),
        sa.Column("texts_ciphertext", sa.LargeBinary(), nullable=True),
        *_ref(_REVISIONS, "created_by_user_id", "users", nullable=False),
        _utc("created_at"),
        _utc("updated_at"),
        _utc("frozen_at", nullable=True),
        *_ref(_REVISIONS, "frozen_by_user_id", "users", nullable=True),
        sa.Column("content_sha256", sa.String(length=64), nullable=True),
        _money("card_unexplained"),
        _money("cash_difference"),
        sa.Column("correction_reason_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("after_close", sa.Boolean(), nullable=False),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=True),
        sa.UniqueConstraint(
            "handover_id", "number", name="uq_handover_revisions_handover_id_number"
        ),
        sa.CheckConstraint(
            "(frozen_at IS NULL) = (content_sha256 IS NULL)",
            name=op.f(f"ck_{_REVISIONS}_frozen_has_content_sha256"),
        ),
    )
    op.create_index(op.f(f"ix_{_REVISIONS}_tenant_id"), _REVISIONS, ["tenant_id"])
    op.create_index(op.f(f"ix_{_REVISIONS}_handover_id"), _REVISIONS, ["handover_id"])
    op.create_index(
        "uq_handover_revisions_one_draft",
        _REVISIONS,
        ["handover_id"],
        unique=True,
        postgresql_where=sa.text("frozen_at IS NULL"),
    )
    _apply_tenant_rls(_REVISIONS)

    op.create_table(
        _LINES,
        *_tenant(_LINES),
        *_ref(_LINES, "revision_id", _REVISIONS, nullable=False),
        _enum("source", "handover_line_source", "pms", "terminal", "fiscal", "count", "adjustment"),
        sa.Column("key", sa.String(length=32), nullable=False),
        _money("amount"),
        sa.Column("quantity", sa.Integer(), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        _enum("origin", "handover_line_origin", "manual", "pms_report"),
        *_ref(_LINES, "updated_by_user_id", "users", nullable=False),
        _utc("updated_at"),
        sa.UniqueConstraint(
            "revision_id", "source", "key", name="uq_handover_lines_revision_id_source_key"
        ),
        sa.CheckConstraint(
            "amount IS NOT NULL OR quantity IS NOT NULL",
            name=op.f(f"ck_{_LINES}_has_amount_or_quantity"),
        ),
    )
    op.create_index(op.f(f"ix_{_LINES}_tenant_id"), _LINES, ["tenant_id"])
    op.create_index(op.f(f"ix_{_LINES}_revision_id"), _LINES, ["revision_id"])
    _apply_tenant_rls(_LINES)

    op.execute(_HANDOVER_GUARD)
    op.execute(
        f"CREATE TRIGGER shift_handover_frozen_guard BEFORE DELETE ON {_HANDOVERS}"
        " FOR EACH ROW EXECUTE FUNCTION shift_handover_frozen_guard()"
    )
    op.execute(_REVISION_GUARD)
    op.execute(
        f"CREATE TRIGGER handover_revision_frozen_guard BEFORE UPDATE OR DELETE ON {_REVISIONS}"
        " FOR EACH ROW EXECUTE FUNCTION handover_revision_frozen_guard()"
    )
    op.execute(_LINE_GUARD)
    op.execute(
        f"CREATE TRIGGER handover_line_frozen_guard BEFORE INSERT OR UPDATE OR DELETE ON {_LINES}"
        " FOR EACH ROW EXECUTE FUNCTION handover_line_frozen_guard()"
    )


def downgrade() -> None:
    # Политики, индексы и триггеры удаляются вместе с таблицами; функции — отдельно.
    op.drop_table(_LINES)
    op.drop_table(_REVISIONS)
    op.drop_table(_HANDOVERS)
    op.execute("DROP FUNCTION handover_line_frozen_guard()")
    op.execute("DROP FUNCTION handover_revision_frozen_guard()")
    op.execute("DROP FUNCTION shift_handover_frozen_guard()")
