"""Миграция 0089 — служебные записки по этапам (spec 0077 §3, issue #1278).

Канон `test_migration_0087`: БД до неё, живой отель, шаг вперёд. Предмет — проверочная
записка прежнего хода удаляется вместе с листом, объяснительная остаётся; старый образ
вставляет членство без колонок этапа; записка нового хода (без адресата) уходит шагом
назад, и шаг вперёд проходит снова.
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

_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000008901")
_AUTHOR = uuid.UUID("00000000-0000-4000-8000-000000008902")
_BOSS = uuid.UUID("00000000-0000-4000-8000-000000008903")
_OLD_MEMO = uuid.UUID("00000000-0000-4000-8000-000000008904")
_EXPLANATION = uuid.UUID("00000000-0000-4000-8000-000000008905")
_NEW_MEMO = uuid.UUID("00000000-0000-4000-8000-000000008906")
_NOW = datetime.now(UTC)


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


def _member(user_id: uuid.UUID) -> list[tuple[str, tuple[object, ...]]]:
    """Учётка и членство так, как их пишет образ до 0089: без колонок этапа."""
    return [
        (
            "INSERT INTO users (id, display_name, status, is_platform_admin, created_at,"
            " updated_at) VALUES ($1, 'Сотрудник', 'active', false, $2, $2)",
            (user_id, _NOW),
        ),
        (
            "INSERT INTO tenant_memberships (id, user_id, tenant_id, role_key, status,"
            " created_at, updated_at) VALUES ($1, $2, $3, 'senior', 'active', $4, $4)",
            (uuid.uuid4(), user_id, _TENANT_ID, _NOW),
        ),
    ]


def _memo(
    memo_id: uuid.UUID, kind: str, addressee: uuid.UUID | None
) -> tuple[str, tuple[object, ...]]:
    return (
        "INSERT INTO memos (id, tenant_id, kind, author_id, addressee_id, title_ciphertext,"
        " body_ciphertext, status, created_at, updated_at, sent_at)"
        " VALUES ($1, $2, $3, $4, $5, '\\x00', '\\x00', 'submitted', $6, $6, $6)",
        (memo_id, _TENANT_ID, kind, _AUTHOR, addressee, _NOW),
    )


async def _seed(dsn: str) -> None:
    await _execute(
        dsn,
        (
            "INSERT INTO tenants (id, slug, name, created_at, updated_at)"
            " VALUES ($1, 'hotel-0089', 'Hotel 0089', $2, $2)",
            (_TENANT_ID, _NOW),
        ),
        *_member(_AUTHOR),
        *_member(_BOSS),
        _memo(_OLD_MEMO, "memo", _BOSS),
        _memo(_EXPLANATION, "explanation", _BOSS),
        (
            "INSERT INTO memo_signatures (id, tenant_id, memo_id, user_id, role, created_at)"
            " VALUES ($1, $2, $3, $4, 'signer', $5)",
            (uuid.uuid4(), _TENANT_ID, _OLD_MEMO, _BOSS, _NOW),
        ),
    )


def _memo_ids(dsn: str) -> set[uuid.UUID]:
    return {row["id"] for row in asyncio.run(_fetch(dsn, "SELECT id FROM memos"))}


@pytest.fixture
def upgraded() -> Iterator[tuple[str, Config]]:
    with temporary_database("0088") as (database_name, alembic_config):
        dsn = database_dsn(database_name)
        asyncio.run(_seed(dsn))
        command.upgrade(alembic_config, "0089")
        yield dsn, alembic_config


def test_old_memos_go_and_explanations_stay(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    assert _memo_ids(dsn) == {_EXPLANATION}
    assert asyncio.run(_fetch(dsn, "SELECT id FROM memo_signatures")) == []
    stages = asyncio.run(
        _fetch(dsn, "SELECT memo_stage, memo_stage_required FROM tenant_memberships")
    )
    assert {(row[0], row[1]) for row in stages} == {(None, False)}


def test_old_image_member_and_new_memo_then_downgrade(upgraded: tuple[str, Config]) -> None:
    dsn, alembic_config = upgraded
    old_image = uuid.UUID("00000000-0000-4000-8000-000000008907")
    asyncio.run(_execute(dsn, *_member(old_image), _memo(_NEW_MEMO, "memo", None)))
    command.downgrade(alembic_config, "0088")
    assert _memo_ids(dsn) == {_EXPLANATION}  # записка без адресата старому образу не по зубам
    command.upgrade(alembic_config, "0089")
    assert _memo_ids(dsn) == {_EXPLANATION}
