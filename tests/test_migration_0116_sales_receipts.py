"""Миграция 0116 — поступления и распределения вместо отметки «оплачено» (spec 0107 §3, #1601).

Канон `test_migration_0091`: БД до неё, отель с запросом, шаг вперёд. Предмет — отмеченная веха
становится поступлением «рукой» (id вехи, основание — номер платёжки) и подтверждённым
распределением на всю сумму; неотмеченная остаётся без денег; шаг назад возвращает отметку
закрытой вехе, и снова вперёд проходит.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal

import asyncpg
import pytest
from alembic import command
from alembic.config import Config

from tests.conftest import database_dsn, temporary_database

_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000011601")
_USER = uuid.UUID("00000000-0000-4000-8000-000000011602")
_INQUIRY = uuid.UUID("00000000-0000-4000-8000-000000011603")
_PAID = uuid.UUID("00000000-0000-4000-8000-000000011604")
_UNPAID = uuid.UUID("00000000-0000-4000-8000-000000011605")
_NOW = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)


async def _execute(dsn: str, *statements: tuple[str, tuple[object, ...]]) -> None:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        for sql, arguments in statements:
            await connection.execute(sql, *arguments)
    finally:
        await connection.close()


async def _fetch(dsn: str, sql: str) -> list[asyncpg.Record]:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        return list(await connection.fetch(sql))
    finally:
        await connection.close()


def _payment(payment_id: uuid.UUID, kind: str, paid: bool) -> tuple[str, tuple[object, ...]]:
    """Веха так, как её пишет образ до 0116: с отметкой «оплачено» или без."""
    return (
        "INSERT INTO sales_payments (id, tenant_id, inquiry_id, kind, amount, due_date,"
        " paid_at, paid_by_user_id, basis, created_at, created_by_user_id)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $8)",
        (
            payment_id,
            _TENANT_ID,
            _INQUIRY,
            kind,
            Decimal("150000.00"),
            date(2026, 12, 20),
            _NOW if paid else None,
            _USER if paid else None,
            "П/п 77" if paid else None,
            _NOW,
        ),
    )


async def _seed(dsn: str) -> None:
    await _execute(
        dsn,
        (
            "INSERT INTO tenants (id, slug, name, created_at, updated_at)"
            " VALUES ($1, 'hotel-0116', 'Hotel 0116', $2, $2)",
            (_TENANT_ID, _NOW),
        ),
        (
            "INSERT INTO users (id, display_name, status, is_platform_admin, created_at,"
            " updated_at) VALUES ($1, 'Менеджер', 'active', false, $2, $2)",
            (_USER, _NOW),
        ),
        (
            "INSERT INTO sales_inquiries (id, tenant_id, number, department, kind, source,"
            " status, summary, received_at, created_at, updated_at)"
            " VALUES ($1, $2, 1, 'rooms', 'group', 'mail', 'in_work', 'Группа', $3, $3, $3)",
            (_INQUIRY, _TENANT_ID, _NOW),
        ),
        _payment(_PAID, "prepayment", paid=True),
        _payment(_UNPAID, "balance", paid=False),
    )


@pytest.fixture
def upgraded() -> Iterator[tuple[str, Config]]:
    with temporary_database("0114") as (database_name, alembic_config):
        dsn = database_dsn(database_name)
        asyncio.run(_seed(dsn))
        command.upgrade(alembic_config, "0116")
        yield dsn, alembic_config


def test_paid_mark_becomes_confirmed_receipt(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    receipts = asyncio.run(
        _fetch(
            dsn,
            "SELECT id, inquiry_id, direction, source, state, received_on, amount,"
            " allocated_amount, external_id, created_by_user_id FROM sales_receipts",
        )
    )
    assert [tuple(row) for row in receipts] == [
        (
            _PAID,
            _INQUIRY,
            "in",
            "manual",
            "received",
            date(2026, 12, 10),
            Decimal("150000.00"),
            Decimal("150000.00"),
            "П/п 77",
            _USER,
        )
    ]
    allocations = asyncio.run(
        _fetch(
            dsn,
            "SELECT receipt_id, payment_id, amount, allocated_by_user_id, confirmed_by_user_id,"
            " confirmed_at FROM sales_receipt_allocations",
        )
    )
    assert [tuple(row) for row in allocations] == [
        (_PAID, _PAID, Decimal("150000.00"), _USER, _USER, _NOW)
    ]


def test_downgrade_returns_the_mark_and_upgrade_again(upgraded: tuple[str, Config]) -> None:
    dsn, alembic_config = upgraded
    command.downgrade(alembic_config, "0114")
    marks = asyncio.run(
        _fetch(dsn, "SELECT id, paid_at, paid_by_user_id FROM sales_payments ORDER BY kind DESC")
    )
    assert [tuple(row) for row in marks] == [(_PAID, _NOW, _USER), (_UNPAID, None, None)]
    command.upgrade(alembic_config, "0116")
    count = asyncio.run(_fetch(dsn, "SELECT count(*) AS n FROM sales_receipt_allocations"))
    assert count[0]["n"] == 1
