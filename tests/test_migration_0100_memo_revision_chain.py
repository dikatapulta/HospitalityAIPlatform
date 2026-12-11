"""Миграция 0100 — доработка цепочкой (spec 0095 §5, §7, #1397, слово основателя 11.12).

Канон `test_migration_0099`: БД на `0099` с открытой доработкой прежнего вида (замок, одно
«Что исправить» на всех) и закрытым поручением; шаг вперёд — открытая доработка забрана, как
«Забрать», у исполнителей очередь 1. Затем открытая цепочка, шаг назад — забрана так же, колонок
цепочки нет; снова вперёд.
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

_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000010001")
_AUTHOR = uuid.UUID("00000000-0000-4000-8000-000000010002")
_LOCKED = uuid.UUID("00000000-0000-4000-8000-000000010003")
_DONE = uuid.UUID("00000000-0000-4000-8000-000000010004")
_CHAIN = uuid.UUID("00000000-0000-4000-8000-000000010005")
_NOW = datetime.now(UTC)


async def _execute(dsn: str, *statements: tuple[str, tuple[object, ...]]) -> None:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        for sql, args in statements:
            await connection.execute(sql, *args)
    finally:
        await connection.close()


def _memo(memo_id: uuid.UUID, status: str) -> tuple[str, tuple[object, ...]]:
    """Записка о возврате; на доработке — с поручившим, «Что исправить» и правом правки."""
    task = status == "revising"
    return (
        "INSERT INTO memos (id, tenant_id, kind, template_key, author_id, title_ciphertext,"
        " body_ciphertext, status, created_at, updated_at, sent_at, revision_assigned_by_id,"
        " revision_note_ciphertext, revision_assigned_at, revision_editor_id,"
        " revision_locked_at) VALUES ($1, $2, 'memo', 'deposit_refund', $3, '\\x00', '\\x00',"
        " $4, $5, $5, $5, $6, $7, $8, $6, $8)",
        (
            memo_id,
            _TENANT_ID,
            _AUTHOR,
            status,
            _NOW,
            _AUTHOR if task else None,
            b"\x00" if task else None,
            _NOW if task else None,
        ),
    )


def _assignee(memo_id: uuid.UUID, *, closed: bool) -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO memo_revision_assignees (id, tenant_id, memo_id, user_id, assigned_by_id,"
        " assigned_at, closed_at) VALUES ($1, $2, $3, $4, $4, $5, $6)",
        (uuid.uuid4(), _TENANT_ID, memo_id, _AUTHOR, _NOW, _NOW if closed else None),
    )


async def _state(dsn: str) -> dict[uuid.UUID, tuple[object, ...]]:
    """Записки: статус, право правки, открытых исполнителей и их очереди (до 0100 — без них)."""
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        found: dict[uuid.UUID, tuple[object, ...]] = {}
        for row in await connection.fetch(
            "SELECT id, status, revision_editor_id IS NOT NULL AS turn FROM memos"
        ):
            rows = await connection.fetch(
                "SELECT * FROM memo_revision_assignees WHERE memo_id = $1", row["id"]
            )
            found[row["id"]] = (
                row["status"],
                row["turn"],
                sum(1 for item in rows if item["closed_at"] is None),
                sorted({item.get("position") for item in rows}, key=str),
            )
        return found
    finally:
        await connection.close()


@pytest.fixture
def upgraded() -> Iterator[tuple[str, Config]]:
    with temporary_database("0099") as (database_name, alembic_config):
        dsn = database_dsn(database_name)
        asyncio.run(
            _execute(
                dsn,
                (
                    "INSERT INTO tenants (id, slug, name, created_at, updated_at)"
                    " VALUES ($1, 'hotel-0100', 'Hotel 0100', $2, $2)",
                    (_TENANT_ID, _NOW),
                ),
                (
                    "INSERT INTO users (id, display_name, status, is_platform_admin,"
                    " created_at, updated_at) VALUES ($1, 'Автор', 'active', false, $2, $2)",
                    (_AUTHOR, _NOW),
                ),
                _memo(_LOCKED, "revising"),
                _assignee(_LOCKED, closed=False),
                _memo(_DONE, "signing"),
                _assignee(_DONE, closed=True),
            )
        )
        command.upgrade(alembic_config, "0100")
        yield dsn, alembic_config


def test_open_lock_style_task_is_recalled(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    assert asyncio.run(_state(dsn)) == {
        _LOCKED: ("signing", False, 0, [1]),
        _DONE: ("signing", False, 0, [1]),
    }


def test_downgrade_recalls_open_chain_and_upgrade_again(upgraded: tuple[str, Config]) -> None:
    dsn, alembic_config = upgraded
    asyncio.run(
        _execute(
            dsn,
            _memo(_CHAIN, "revising"),
            (
                "INSERT INTO memo_revision_assignees (id, tenant_id, memo_id, user_id,"
                " assigned_by_id, assigned_at, position, note_ciphertext, done_at, revision)"
                " VALUES ($1, $2, $3, $4, $4, $5, 2, '\\x00', $5, 2)",
                (uuid.uuid4(), _TENANT_ID, _CHAIN, _AUTHOR, _NOW),
            ),
        )
    )
    assert asyncio.run(_state(dsn))[_CHAIN] == ("revising", True, 1, [2])
    command.downgrade(alembic_config, "0099")
    assert asyncio.run(_state(dsn))[_CHAIN] == ("signing", False, 0, [None])
    command.upgrade(alembic_config, "0100")
    assert asyncio.run(_state(dsn))[_CHAIN] == ("signing", False, 0, [1])
