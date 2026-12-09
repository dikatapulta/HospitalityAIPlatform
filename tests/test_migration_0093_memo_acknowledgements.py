"""Миграция 0093 — лист ознакомления служебных записок (spec 0077 §13, #1371).

Канон `test_migration_0072`: БД до `0091`, записка прежнего хода, шаг вперёд — у неё пустой
выбор «На ознакомление»; затем записка `issued`, шаг назад (её удаляет — статуса старый образ
не знает, прежняя остаётся) и снова вперёд.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import asyncpg
import pytest
from alembic import command
from alembic.config import Config

from tests.conftest import database_dsn, temporary_database

_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000009301")
_AUTHOR = uuid.UUID("00000000-0000-4000-8000-000000009302")
_OLD = uuid.UUID("00000000-0000-4000-8000-000000009303")
_ISSUED = uuid.UUID("00000000-0000-4000-8000-000000009304")
_NOW = datetime.now(UTC)


async def _execute(dsn: str, *statements: tuple[str, tuple[object, ...]]) -> None:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        for sql, args in statements:
            await connection.execute(sql, *args)
    finally:
        await connection.close()


def _memo(memo_id: uuid.UUID, status: str) -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO memos (id, tenant_id, kind, author_id, title_ciphertext, body_ciphertext,"
        " status, created_at, updated_at, sent_at) VALUES ($1, $2, 'memo', $3, '\\x00', '\\x00',"
        " $4, $5, $5, $5)",
        (memo_id, _TENANT_ID, _AUTHOR, status, _NOW),
    )


async def _memos(dsn: str) -> dict[uuid.UUID, tuple[str, ...]]:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        columns = {
            row["column_name"]
            for row in await connection.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'memos'"
            )
        }
        if "ack_service_keys" not in columns:
            rows = await connection.fetch("SELECT id, status FROM memos")
            return {row["id"]: (row["status"],) for row in rows}
        rows = await connection.fetch("SELECT id, status, ack_service_keys FROM memos")
        return {row["id"]: (row["status"], *row["ack_service_keys"]) for row in rows}
    finally:
        await connection.close()


@pytest.fixture
def upgraded() -> Iterator[tuple[str, Config]]:
    with temporary_database("0091") as (database_name, alembic_config):
        dsn = database_dsn(database_name)
        asyncio.run(
            _execute(
                dsn,
                (
                    "INSERT INTO tenants (id, slug, name, created_at, updated_at)"
                    " VALUES ($1, 'hotel-0093', 'Hotel 0093', $2, $2)",
                    (_TENANT_ID, _NOW),
                ),
                (
                    "INSERT INTO users (id, display_name, status, is_platform_admin,"
                    " created_at, updated_at) VALUES ($1, 'Автор', 'active', false, $2, $2)",
                    (_AUTHOR, _NOW),
                ),
                _memo(_OLD, "approved"),
            )
        )
        command.upgrade(alembic_config, "0093")
        yield dsn, alembic_config


def test_old_memo_gets_an_empty_choice(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    assert asyncio.run(_memos(dsn)) == {_OLD: ("approved",)}


def test_downgrade_drops_issued_and_upgrade_again(upgraded: tuple[str, Config]) -> None:
    dsn, alembic_config = upgraded
    asyncio.run(_execute(dsn, _memo(_ISSUED, "issued")))
    command.downgrade(alembic_config, "0091")
    assert asyncio.run(_memos(dsn)) == {_OLD: ("approved",)}
    command.upgrade(alembic_config, "0093")
    assert asyncio.run(_memos(dsn)) == {_OLD: ("approved",)}
