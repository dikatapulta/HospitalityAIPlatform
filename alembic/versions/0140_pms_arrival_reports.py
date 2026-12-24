"""integrations/pms: снимок отчёта заездов Opera; эпизод «устарел» в prearrival_sync_state

Revision ID: 0140
Revises: 0139
Create Date: 2026-12-24

Spec 0101 §3, §7 (issue #1551): третий файл адаптера Opera — отчёт заездов. Адаптер
принимает его маршрутом `opera-arrivals` и хранит последний принятый файл отеля:

- `pms_arrival_reports` — строка на отель: `source_id` файла, момент приёма, хэш (повтор
  того же файла в пределах минуты), `rows` — массив `{booking_ref, arrival}`,
  `contacts_ciphertext` — почта и язык строк шифртекстом (`platform/field_encryption`, AAD —
  отель, таблица, файл). Почта ложится, только когда письма включены, и стирается шагом
  воркера, когда их выключили или файл старше суток. Тенантная, RLS по канону 0002;
- `prearrival_sync_state.stale_alerted_at` — эпизод «отчёт заездов устарел»
  (ERR-PREARRIVAL-004): алерт на входе, «снова приходит» — на выходе; `last_taken_at` —
  момент приёма применённого отчёта: с него полоса кабинета «Заезды из Opera не обновлялись с …».

Новая таблица и колонки без значения — старый образ их не видит, шаг обратно-совместим.
Downgrade удаляет таблицу вместе с последним файлом и политикой: сверка заездов отвечает
«отчётов ещё не было», пока не придёт следующий файл (раз в 30–60 минут).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0140"
down_revision = "0139"
branch_labels = None
depends_on = None

_TABLE = "pms_arrival_reports"
_STATE = "prearrival_sync_state"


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


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "rows", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("contacts_ciphertext", sa.LargeBinary(), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_TABLE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f(f"pk_{_TABLE}")),
    )
    _apply_tenant_rls(_TABLE)
    op.add_column(_STATE, sa.Column("last_taken_at", sa.DateTime(timezone=True)))
    op.add_column(_STATE, sa.Column("stale_alerted_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column(_STATE, "stale_alerted_at")
    op.drop_column(_STATE, "last_taken_at")
    # Политика удаляется вместе с таблицей.
    op.drop_table(_TABLE)
