"""Opera для продаж: третий вид отчёта — выручка по источникам (`production`)

Revision ID: 0148
Revises: 0147
Create Date: 2026-12-25

Spec 0100 §2 (issue #1522, второй PR): отчёт «выручка по источникам» приходит тем же маршрутом
загрузки, что наличие по категориям и блоки (0145), и ложится в те же таблицы. Меняются только
перечни вида отчёта в CHECK:

- `pms_sales_feeds.report` — у адаптера `opera_report`, строки последнего принятого файла;
- `sales_pms_report_state.report` — у модуля `sales`, эпизод молчания отчёта (ERR-SALES-080).

Новый перечень шире прежнего: старому образу шаг не мешает — вида `production` он не пишет и не
читает. Downgrade удаляет строки нового вида (первый же файл после подъёма вернёт данные)
и возвращает прежний перечень.
"""

from __future__ import annotations

from alembic import op

revision = "0148"
down_revision = "0147"
branch_labels = None
depends_on = None

_TABLES = ("pms_sales_feeds", "sales_pms_report_state")
_BEFORE = "report IN ('availability_by_type', 'blocks')"
_AFTER = "report IN ('availability_by_type', 'blocks', 'production')"


def _backfill_tenant_table(sql: str) -> None:
    """КАНОН (копия из миграции 0002 — обоснование в её докстринге)."""
    op.execute("SET LOCAL row_security = off")
    op.execute(sql)
    op.execute("SET LOCAL row_security = on")


def _replace_report_check(table_name: str, condition: str) -> None:
    name = op.f(f"ck_{table_name}_report_known")
    op.drop_constraint(name, table_name, type_="check")
    op.create_check_constraint(name, table_name, condition)


def upgrade() -> None:
    for table_name in _TABLES:
        _replace_report_check(table_name, _AFTER)


def downgrade() -> None:
    for table_name in _TABLES:
        _backfill_tenant_table(f"DELETE FROM {table_name} WHERE report = 'production'")
        _replace_report_check(table_name, _BEFORE)
