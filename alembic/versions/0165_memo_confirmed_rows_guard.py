"""служебные записки: подтверждённые строки база не даёт править и удалять

Revision ID: 0165
Revises: 0164
Create Date: 2026-12-30

Spec 0117 §5 (issue #1917) — триггеры по образцу 0147:

- `memo_executions`, `memo_banquet_changes` — только вставка;
- `memo_banquet_standards` — предложенную версию можно только утвердить: числа, вид, номер и кто
  предложил не меняются; утверждённая не меняется вовсе;
- `memo_signatures` — подписанная строка листа (`signed_at`) не меняется и не удаляется. Строку без
  подписи черновик и отправка заменяют по-прежнему, подпись её заполняет.

Имя и должность на день подтверждения исправляются и у подтверждённой строки: их правит psql по
обращению сотрудника (рунбук subject-requests-staff §4), в подтверждаемое они не входят. Удаление
пропускается только каскадом (`pg_trigger_depth() > 1`): записка уходит по сроку хранения,
мероприятие — с последней запиской, отель — целиком (оффбординг #1191).

Триггеры действуют и на владельца схемы: миграция, которой нужен бэкфилл этих таблиц, выключает
триггер на свой UPDATE сама. Данные и колонки не меняются, код подтверждённых строк не правит — шаг
обратно-совместим; downgrade удаляет триггеры и функции.
"""

from __future__ import annotations

from alembic import op

revision = "0165"
down_revision = "0164"
branch_labels = None
depends_on = None

_MARK_GUARD = """
CREATE FUNCTION memo_mark_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    kept RECORD;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF pg_trigger_depth() = 1 THEN
            RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN OLD;
    END IF;
    kept := NEW;
    kept.signer_name := OLD.signer_name;
    kept.signer_job_title := OLD.signer_job_title;
    IF kept IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END
$$
"""

_SIGNATURE_GUARD = """
CREATE FUNCTION memo_signature_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    kept RECORD;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.signed_at IS NOT NULL AND pg_trigger_depth() = 1 THEN
            RAISE EXCEPTION 'signed memo_signatures row is not deleted'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN OLD;
    END IF;
    kept := NEW;
    kept.signer_name := OLD.signer_name;
    kept.signer_job_title := OLD.signer_job_title;
    IF OLD.signed_at IS NOT NULL AND kept IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION 'signed memo_signatures row is immutable'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END
$$
"""

_STANDARD_GUARD = """
CREATE FUNCTION memo_banquet_standard_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    kept RECORD;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF pg_trigger_depth() = 1 THEN
            RAISE EXCEPTION 'memo_banquet_standards version is not deleted'
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN OLD;
    END IF;
    kept := NEW;
    kept.approver_job_title := OLD.approver_job_title;
    IF OLD.approved_at IS NULL THEN
        kept.approved_at := NULL;
        kept.approved_by_id := OLD.approved_by_id;
        kept.method := OLD.method;
        kept.proof_ciphertext := OLD.proof_ciphertext;
    END IF;
    IF kept IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION 'memo_banquet_standards version is immutable, it is only approved'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END
$$
"""

_FUNCTIONS = (_MARK_GUARD, _SIGNATURE_GUARD, _STANDARD_GUARD)
_GUARDS = (
    ("memo_executions", "memo_mark_guard"),
    ("memo_banquet_changes", "memo_mark_guard"),
    ("memo_signatures", "memo_signature_guard"),
    ("memo_banquet_standards", "memo_banquet_standard_guard"),
)


def upgrade() -> None:
    for function_sql in _FUNCTIONS:
        op.execute(function_sql)
    for table, guard in _GUARDS:
        op.execute(
            f"CREATE TRIGGER {guard} BEFORE UPDATE OR DELETE ON {table}"
            f" FOR EACH ROW EXECUTE FUNCTION {guard}()"
        )


def downgrade() -> None:
    for table, guard in _GUARDS:
        op.execute(f"DROP TRIGGER {guard} ON {table}")
    for guard in dict.fromkeys(guard for _, guard in _GUARDS):
        op.execute(f"DROP FUNCTION {guard}()")
