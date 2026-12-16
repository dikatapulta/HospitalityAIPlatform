"""Миграция 0107 — таблицы бюджетов подразделений и `tenant_memberships.budget_access`
(spec 0093 §3, issue #1317).

Канон `test_migration_0087`: БД до неё, членство живого отеля, шаг вперёд. Предмет — у
живого членства отметки нет, старый образ вставляет членство без колонки, записка, стёртая
сроком хранения, оставляет закупку с номером, а шаг назад и снова вперёд проходит.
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

_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000010101")
_LIVE = uuid.UUID("00000000-0000-4000-8000-000000010102")
_OLD_IMAGE = uuid.UUID("00000000-0000-4000-8000-000000010103")
_NOW = datetime.now(UTC)


async def _insert_member(dsn: str, user_id: uuid.UUID) -> None:
    """Членство так, как его пишет образ до 0107: без колонки отметки бюджетов."""
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        await connection.execute(
            "INSERT INTO users (id, display_name, status, is_platform_admin,"
            " created_at, updated_at) VALUES ($1, 'Сотрудник', 'active', false, $2, $2)",
            user_id,
            _NOW,
        )
        await connection.execute(
            "INSERT INTO tenant_memberships (id, user_id, tenant_id, role_key, status,"
            " created_at, updated_at) VALUES ($1, $2, $3, 'staff', 'active', $4, $4)",
            uuid.uuid4(),
            user_id,
            _TENANT_ID,
            _NOW,
        )
    finally:
        await connection.close()


async def _seed(dsn: str) -> None:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        await connection.execute(
            "INSERT INTO tenants (id, slug, name, created_at, updated_at)"
            " VALUES ($1, 'hotel-0107', 'Hotel 0107', $2, $2)",
            _TENANT_ID,
            _NOW,
        )
    finally:
        await connection.close()
    await _insert_member(dsn, _LIVE)


async def _marks(dsn: str) -> dict[uuid.UUID, str | None]:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        rows = await connection.fetch("SELECT user_id, budget_access FROM tenant_memberships")
    finally:
        await connection.close()
    return {row["user_id"]: row["budget_access"] for row in rows}


async def _purchase_outlives_memo(dsn: str) -> tuple[uuid.UUID | None, str | None]:
    """Владелец схемы (RLS его не держит) пишет записку и закупку, потом стирает записку."""
    memo_id, department_id = uuid.uuid4(), uuid.uuid4()
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        await connection.execute(
            "INSERT INTO memos (id, tenant_id, kind, author_id, title_ciphertext,"
            " body_ciphertext, status, created_at, updated_at)"
            " VALUES ($1, $2, 'memo', $3, '\\x00', '\\x00', 'approved', $4, $4)",
            memo_id,
            _TENANT_ID,
            _LIVE,
            _NOW,
        )
        await connection.execute(
            "INSERT INTO departments (id, tenant_id, name, created_at)"
            " VALUES ($1, $2, 'Кухня', $3)",
            department_id,
            _TENANT_ID,
            _NOW,
        )
        await connection.execute(
            "INSERT INTO purchases (id, tenant_id, memo_id, memo_number, department_id,"
            " author_id, amount, description_ciphertext, state, created_at, updated_at)"
            " VALUES ($1, $2, $3, 'СЗ-2027/1', $4, $5, 100, '\\x00', 'approved', $6, $6)",
            uuid.uuid4(),
            _TENANT_ID,
            memo_id,
            department_id,
            _LIVE,
            _NOW,
        )
        await connection.execute("DELETE FROM memos WHERE id = $1", memo_id)
        row = await connection.fetchrow("SELECT memo_id, memo_number FROM purchases")
    finally:
        await connection.close()
    assert row is not None
    return row["memo_id"], row["memo_number"]


@pytest.fixture
def upgraded() -> Iterator[tuple[str, Config]]:
    with temporary_database("0106") as (database_name, alembic_config):
        dsn = database_dsn(database_name)
        asyncio.run(_seed(dsn))
        command.upgrade(alembic_config, "0107")
        yield dsn, alembic_config


def test_live_and_old_image_members_have_no_mark(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    asyncio.run(_insert_member(dsn, _OLD_IMAGE))
    assert asyncio.run(_marks(dsn)) == {_LIVE: None, _OLD_IMAGE: None}


def test_purchase_keeps_memo_number_when_memo_is_erased(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    assert asyncio.run(_purchase_outlives_memo(dsn)) == (None, "СЗ-2027/1")


def test_downgrade_and_upgrade_again(upgraded: tuple[str, Config]) -> None:
    dsn, alembic_config = upgraded
    command.downgrade(alembic_config, "0106")
    command.upgrade(alembic_config, "0107")
    assert asyncio.run(_marks(dsn)) == {_LIVE: None}
