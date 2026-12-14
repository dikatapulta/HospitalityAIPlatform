"""Миграция 0099 — редакции записки о возврате депозита и доработка (spec 0095 §5, §7, #1397).

Канон `test_migration_0093`: БД до `0098`, записка прежнего хода со строкой листа, шаг вперёд —
у строки редакция 1; затем записка на доработке и записка с редакцией 2, шаг назад (обе
удаляются — старый образ не знает ни статуса, ни редакций, прежняя остаётся) и снова вперёд.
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

_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000009901")
_AUTHOR = uuid.UUID("00000000-0000-4000-8000-000000009902")
_OLD = uuid.UUID("00000000-0000-4000-8000-000000009903")
_REVISING = uuid.UUID("00000000-0000-4000-8000-000000009904")
_EDITED = uuid.UUID("00000000-0000-4000-8000-000000009905")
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
        "INSERT INTO memos (id, tenant_id, kind, template_key, author_id, title_ciphertext,"
        " body_ciphertext, status, created_at, updated_at, sent_at) VALUES ($1, $2, 'memo',"
        " 'deposit_refund', $3, '\\x00', '\\x00', $4, $5, $5, $5)",
        (memo_id, _TENANT_ID, _AUTHOR, status, _NOW),
    )


def _signature(memo_id: uuid.UUID) -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO memo_signatures (id, tenant_id, memo_id, user_id, role, response,"
        " created_at) VALUES ($1, $2, $3, $4, 'author', 'signed', $5)",
        (uuid.uuid4(), _TENANT_ID, memo_id, _AUTHOR, _NOW),
    )


async def _state(dsn: str) -> dict[uuid.UUID, tuple[object, ...]]:
    """Записки и редакции их строк листа (до 0099 колонки нет — пусто)."""
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        columns = {
            row["column_name"]
            for row in await connection.fetch(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = 'memo_signatures'"
            )
        }
        found: dict[uuid.UUID, tuple[object, ...]] = {
            row["id"]: (row["status"],)
            for row in await connection.fetch("SELECT id, status FROM memos")
        }
        if "revision" in columns:
            for row in await connection.fetch("SELECT memo_id, revision FROM memo_signatures"):
                found[row["memo_id"]] += (row["revision"],)
        return found
    finally:
        await connection.close()


@pytest.fixture
def upgraded() -> Iterator[tuple[str, Config]]:
    with temporary_database("0098") as (database_name, alembic_config):
        dsn = database_dsn(database_name)
        asyncio.run(
            _execute(
                dsn,
                (
                    "INSERT INTO tenants (id, slug, name, created_at, updated_at)"
                    " VALUES ($1, 'hotel-0099', 'Hotel 0099', $2, $2)",
                    (_TENANT_ID, _NOW),
                ),
                (
                    "INSERT INTO users (id, display_name, status, is_platform_admin,"
                    " created_at, updated_at) VALUES ($1, 'Автор', 'active', false, $2, $2)",
                    (_AUTHOR, _NOW),
                ),
                _memo(_OLD, "approved"),
                _signature(_OLD),
            )
        )
        command.upgrade(alembic_config, "0099")
        yield dsn, alembic_config


def test_old_signature_belongs_to_the_first_revision(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    assert asyncio.run(_state(dsn)) == {_OLD: ("approved", 1)}


def test_downgrade_drops_revised_memos_and_upgrade_again(upgraded: tuple[str, Config]) -> None:
    dsn, alembic_config = upgraded
    asyncio.run(
        _execute(
            dsn,
            _memo(_REVISING, "revising"),
            _memo(_EDITED, "signing"),
            (
                "INSERT INTO memo_revisions (id, tenant_id, memo_id, number, body_ciphertext,"
                " deposit_ciphertext, content_hash_ciphertext, editor_id, method,"
                " proof_ciphertext, editor_name, created_at) VALUES ($1, $2, $3, 2, '\\x00',"
                " '\\x00', '\\x00', $4, 'password', '\\x00', 'Автор', $5)",
                (uuid.uuid4(), _TENANT_ID, _EDITED, _AUTHOR, _NOW),
            ),
            (
                "INSERT INTO memo_revision_assignees (id, tenant_id, memo_id, user_id,"
                " assigned_by_id, assigned_at) VALUES ($1, $2, $3, $4, $4, $5)",
                (uuid.uuid4(), _TENANT_ID, _REVISING, _AUTHOR, _NOW),
            ),
        )
    )
    command.downgrade(alembic_config, "0098")
    assert asyncio.run(_state(dsn)) == {_OLD: ("approved",)}
    command.upgrade(alembic_config, "0099")
    assert asyncio.run(_state(dsn)) == {_OLD: ("approved", 1)}
