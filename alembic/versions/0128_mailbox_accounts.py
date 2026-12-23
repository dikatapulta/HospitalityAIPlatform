"""почта отдела: ящики отеля адаптера IMAP/SMTP — серверы, логин, пароль шифртекстом

Revision ID: 0128
Revises: 0122
Create Date: 2026-12-23

Spec 0100 §3, issue #1523. Номера 0123–0127 заняты ветками других окон: кто сливается
позже, ставит `down_revision` на миграцию слитого раньше.

- `mailbox_accounts` — строка на общий ящик отдела отеля: адрес (как в конфиге отдела),
  серверы IMAP и SMTP с портом и способом TLS, логин и пароль — шифртекст
  `platform/field_encryption` с AAD строки; класть ли отправленное в «Отправленные» и имя
  этой папки; дата, с которой читаются «Входящие». Ключ — (отель, адрес). Строку заводит
  суперадмин командой
  `python -m hospitality.tools.mailbox_account`.

Таблица новая, тенантная, RLS по канону 0002. Шаг обратно-совместим: старый образ новой
таблицы не видит. Downgrade удаляет таблицу — пароли ящиков заводятся заново.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0128"
down_revision = "0122"
branch_labels = None
depends_on = None

_TABLE = "mailbox_accounts"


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


def _check(name: str, condition: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(condition, name=op.f(f"ck_{_TABLE}_{name}"))


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f(f"fk_{_TABLE}_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.Column("address", sa.String(length=254), nullable=False),
        sa.Column("imap_host", sa.String(length=253), nullable=False),
        sa.Column("imap_port", sa.Integer(), nullable=False),
        sa.Column("imap_security", sa.String(length=8), nullable=False),
        sa.Column("smtp_host", sa.String(length=253), nullable=False),
        sa.Column("smtp_port", sa.Integer(), nullable=False),
        sa.Column("smtp_security", sa.String(length=8), nullable=False),
        sa.Column("username", sa.String(length=254), nullable=False),
        sa.Column("secret_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("save_to_sent", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("sent_folder", sa.String(length=255), nullable=True),
        sa.Column("read_since", sa.Date(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE}")),
        sa.UniqueConstraint("tenant_id", "address", name="uq_mailbox_accounts_address"),
        _check("imap_security", "imap_security IN ('ssl', 'starttls')"),
        _check("smtp_security", "smtp_security IN ('ssl', 'starttls')"),
        _check("imap_port", "imap_port BETWEEN 1 AND 65535"),
        _check("smtp_port", "smtp_port BETWEEN 1 AND 65535"),
    )
    op.create_index(op.f(f"ix_{_TABLE}_tenant_id"), _TABLE, ["tenant_id"])
    _apply_tenant_rls(_TABLE)


def downgrade() -> None:
    # Политика и индекс удаляются вместе с таблицей.
    op.drop_table(_TABLE)
