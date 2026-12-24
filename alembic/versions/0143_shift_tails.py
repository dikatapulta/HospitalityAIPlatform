"""передача смены: хвосты — позиция номера с историей и снимок в редакции

Revision ID: 0143
Revises: 0142
Create Date: 2026-12-24

Spec 0103 §3, §5 (issue #1562):

- `shift_tails` — хвост номера: номер, вид, сумма и валюта, суть шифртекстом, исход
  (`NULL` — открыт), `stay_id` без FK (граница модулей), `guest_left_at`;
- `shift_tail_events` — история хвоста, только вставка;
- `handover_tail_lines` — хвосты в редакции кассы при фиксации, без текста — его хэш.

Все три тенантные, RLS по канону 0002. История только дописывается: триггер отвергает её
правку — кроме стирания текста (`text_ciphertext` → NULL, остальное как было; срок текстов
гостя и обращение гостя, spec 0103 §8) — и удаление строки, у которой есть хвост; хвост с
историей (она есть у каждого: «записан») не удаляется сам, чтобы с ним не ушла она. Снимок
в редакции не меняется: вставка — только в незамороженную редакцию, правка — никогда,
удаление — пока редакция не заморожена. Прочее удаление пропускается только каскадом
(`pg_trigger_depth() > 1`), как в 0134: отель удаляется целиком (оффбординг #1191).
Условия `EXISTS` — тоже канон 0134: проверка изоляции (`tests/test_property_tenant_isolation.py`)
удаляет от имени отеля его строки без родителя.
Новые таблицы, старый образ их не видит — шаг обратно-совместим; downgrade удаляет таблицы
вместе с политиками и индексами, затем функции триггеров.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.schema import SchemaItem

revision = "0143"
down_revision = "0142"
branch_labels = None
depends_on = None

_TAILS = "shift_tails"
_EVENTS = "shift_tail_events"
_LINES = "handover_tail_lines"
_KINDS = (
    "pay_later",
    "deposit",
    "valuables",
    "fine",
    "late_checkout",
    "transfer_unpaid",
    "payment_failing",
    "other",
)
_OUTCOMES = ("paid", "returned", "written_off", "mistake")

_TAIL_GUARD = """
CREATE FUNCTION shift_tail_delete_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF pg_trigger_depth() = 1 AND EXISTS (
        SELECT 1 FROM shift_tail_events WHERE tail_id = OLD.id
    ) THEN
        RAISE EXCEPTION 'shift tail is not deleted, its history is append-only'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN OLD;
END
$$
"""
_EVENT_GUARD = """
CREATE FUNCTION shift_tail_event_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF pg_trigger_depth() = 1 AND EXISTS (
            SELECT 1 FROM shift_tails WHERE id = OLD.tail_id
        ) THEN
            RAISE EXCEPTION 'shift tail history is append-only'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN OLD;
    END IF;
    IF NEW.text_ciphertext IS NULL AND (
        NEW.id, NEW.tenant_id, NEW.tail_id, NEW.event, NEW.field, NEW.value_before,
        NEW.value_after, NEW.outcome, NEW.proof_ciphertext, NEW.actor_user_id, NEW.created_at
    ) IS NOT DISTINCT FROM (
        OLD.id, OLD.tenant_id, OLD.tail_id, OLD.event, OLD.field, OLD.value_before,
        OLD.value_after, OLD.outcome, OLD.proof_ciphertext, OLD.actor_user_id, OLD.created_at
    ) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'shift tail history is append-only, only its text is erased'
        USING ERRCODE = 'integrity_constraint_violation';
END
$$
"""
_LINE_GUARD = """
CREATE FUNCTION handover_tail_line_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF pg_trigger_depth() = 1 AND EXISTS (
            SELECT 1 FROM handover_revisions
            WHERE id = OLD.revision_id AND frozen_at IS NOT NULL
        ) THEN
            RAISE EXCEPTION 'tails of a frozen handover revision are not deleted'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' OR EXISTS (
        SELECT 1 FROM handover_revisions
        WHERE id = NEW.revision_id AND frozen_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'tails of a frozen handover revision are immutable'
            USING ERRCODE = 'integrity_constraint_violation';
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


def _enum(
    name: str, type_name: str, values: tuple[str, ...], *, nullable: bool
) -> sa.Column[object]:
    return sa.Column(
        name, sa.Enum(*values, name=type_name, native_enum=False, length=16), nullable=nullable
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


def _guard(name: str, table: str, events: str, function_sql: str) -> None:
    op.execute(function_sql)
    op.execute(
        f"CREATE TRIGGER {name} BEFORE {events} ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()"
    )


def upgrade() -> None:
    op.create_table(
        _TAILS,
        *_tenant(_TAILS),
        sa.Column("rooms", sa.String(length=24), nullable=False),
        sa.Column("stay_id", sa.Uuid(), nullable=True),
        _enum("kind", "shift_tail_kind", _KINDS, nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=True),
        sa.Column("had_amount", sa.Boolean(), nullable=False),
        sa.Column("text_ciphertext", sa.LargeBinary(), nullable=True),
        _utc("text_erased_at", nullable=True),
        _enum("outcome", "shift_tail_outcome", _OUTCOMES, nullable=True),
        _utc("guest_left_at", nullable=True),
        *_ref(_TAILS, "created_by_user_id", "users", nullable=False),
        _utc("created_at"),
        _utc("updated_at"),
        *_ref(_TAILS, "closed_by_user_id", "users", nullable=True),
        _utc("closed_at", nullable=True),
        sa.CheckConstraint(
            "(amount IS NULL) = (currency IS NULL)", name=op.f(f"ck_{_TAILS}_amount_has_currency")
        ),
        sa.CheckConstraint(
            "(outcome IS NULL) = (closed_at IS NULL)",
            name=op.f(f"ck_{_TAILS}_closed_has_outcome"),
        ),
        sa.CheckConstraint(
            "amount IS NULL OR amount > 0", name=op.f(f"ck_{_TAILS}_amount_positive")
        ),
    )
    op.create_index(op.f(f"ix_{_TAILS}_tenant_id"), _TAILS, ["tenant_id"])
    op.create_index(op.f(f"ix_{_TAILS}_stay_id"), _TAILS, ["stay_id"])
    op.create_index(op.f(f"ix_{_TAILS}_created_at"), _TAILS, ["created_at"])
    _apply_tenant_rls(_TAILS)

    op.create_table(
        _EVENTS,
        *_tenant(_EVENTS),
        *_ref(_EVENTS, "tail_id", _TAILS, nullable=False),
        _enum(
            "event",
            "shift_tail_event",
            ("opened", "changed", "note", "closed", "reopened", "text_erased"),
            nullable=False,
        ),
        sa.Column("field", sa.String(length=16), nullable=True),
        sa.Column("value_before", sa.String(length=40), nullable=True),
        sa.Column("value_after", sa.String(length=40), nullable=True),
        sa.Column("text_ciphertext", sa.LargeBinary(), nullable=True),
        _enum("outcome", "shift_tail_event_outcome", _OUTCOMES, nullable=True),
        sa.Column("proof_ciphertext", sa.LargeBinary(), nullable=True),
        *_ref(_EVENTS, "actor_user_id", "users", nullable=False),
        _utc("created_at"),
    )
    op.create_index(op.f(f"ix_{_EVENTS}_tenant_id"), _EVENTS, ["tenant_id"])
    op.create_index(op.f(f"ix_{_EVENTS}_tail_id"), _EVENTS, ["tail_id"])
    _apply_tenant_rls(_EVENTS)

    op.create_table(
        _LINES,
        *_tenant(_LINES),
        *_ref(_LINES, "revision_id", "handover_revisions", nullable=False),
        sa.Column("tail_id", sa.Uuid(), nullable=False),
        sa.Column("rooms", sa.String(length=24), nullable=False),
        _enum("kind", "handover_tail_line_kind", _KINDS, nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=True),
        _enum("outcome", "handover_tail_line_outcome", _OUTCOMES, nullable=True),
        sa.Column("text_sha256", sa.String(length=64), nullable=True),
        sa.UniqueConstraint("revision_id", "tail_id", name="uq_handover_tail_lines_revision_tail"),
    )
    op.create_index(op.f(f"ix_{_LINES}_tenant_id"), _LINES, ["tenant_id"])
    op.create_index(op.f(f"ix_{_LINES}_revision_id"), _LINES, ["revision_id"])
    _apply_tenant_rls(_LINES)

    _guard("shift_tail_delete_guard", _TAILS, "DELETE", _TAIL_GUARD)
    _guard("shift_tail_event_guard", _EVENTS, "UPDATE OR DELETE", _EVENT_GUARD)
    _guard("handover_tail_line_guard", _LINES, "INSERT OR UPDATE OR DELETE", _LINE_GUARD)


def downgrade() -> None:
    # Политики, индексы и триггеры удаляются вместе с таблицами; функции — отдельно.
    op.drop_table(_LINES)
    op.drop_table(_EVENTS)
    op.drop_table(_TAILS)
    op.execute("DROP FUNCTION handover_tail_line_guard()")
    op.execute("DROP FUNCTION shift_tail_event_guard()")
    op.execute("DROP FUNCTION shift_tail_delete_guard()")
