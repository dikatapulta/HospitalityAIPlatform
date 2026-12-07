"""Миграция 0091 — снимок имени и должности в подписи записки (issue #1335).

Канон `test_migration_0089`: БД до неё, живой отель, шаг вперёд. Предмет — подтверждённые
строки листа получают нынешние имя и должность (у стёртой учётки должности нет — снимок без
неё), неподтверждённая остаётся без снимка; старый образ вставляет строку листа и журнала без
новых колонок; шаг назад и снова вперёд проходят.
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

_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000009101")
_AUTHOR = uuid.UUID("00000000-0000-4000-8000-000000009102")
_SIGNER = uuid.UUID("00000000-0000-4000-8000-000000009103")
_WAITING = uuid.UUID("00000000-0000-4000-8000-000000009104")
_MEMO = uuid.UUID("00000000-0000-4000-8000-000000009105")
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


def _member(
    user_id: uuid.UUID, name: str, job_title: str | None, status: str = "active"
) -> list[tuple[str, tuple[object, ...]]]:
    return [
        (
            "INSERT INTO users (id, display_name, status, is_platform_admin, created_at,"
            " updated_at) VALUES ($1, $2, $3, false, $4, $4)",
            (user_id, name, status, _NOW),
        ),
        (
            "INSERT INTO tenant_memberships (id, user_id, tenant_id, role_key, status,"
            " job_title, created_at, updated_at)"
            " VALUES ($1, $2, $3, 'senior', 'active', $4, $5, $5)",
            (uuid.uuid4(), user_id, _TENANT_ID, job_title, _NOW),
        ),
    ]


def _signature(user_id: uuid.UUID, role: str, signed: bool) -> tuple[str, tuple[object, ...]]:
    """Строка листа так, как её пишет образ до 0091: без снимка."""
    return (
        "INSERT INTO memo_signatures (id, tenant_id, memo_id, user_id, role, stage, response,"
        " signed_at, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
        (
            uuid.uuid4(),
            _TENANT_ID,
            _MEMO,
            user_id,
            role,
            None if role == "author" else 1,
            "signed" if signed else None,
            _NOW if signed else None,
            _NOW,
        ),
    )


async def _seed(dsn: str) -> None:
    await _execute(
        dsn,
        (
            "INSERT INTO tenants (id, slug, name, created_at, updated_at)"
            " VALUES ($1, 'hotel-0091', 'Hotel 0091', $2, $2)",
            (_TENANT_ID, _NOW),
        ),
        *_member(_AUTHOR, "Айгуль Автор", None, status="erased"),
        *_member(_SIGNER, "Финансовый директор", "Финансовый директор"),
        *_member(_WAITING, "Дана Ждёт", "Шеф-повар"),
        (
            "INSERT INTO memos (id, tenant_id, kind, author_id, title_ciphertext,"
            " body_ciphertext, status, current_stage, created_at, updated_at, sent_at)"
            " VALUES ($1, $2, 'memo', $3, '\\x00', '\\x00', 'signing', 1, $4, $4, $4)",
            (_MEMO, _TENANT_ID, _AUTHOR, _NOW),
        ),
        _signature(_AUTHOR, "author", signed=True),
        _signature(_SIGNER, "signer", signed=True),
        _signature(_WAITING, "signer", signed=False),
    )


def _snapshots(dsn: str) -> dict[uuid.UUID, tuple[str | None, str | None]]:
    rows = asyncio.run(
        _fetch(dsn, "SELECT user_id, signer_name, signer_job_title FROM memo_signatures")
    )
    return {row["user_id"]: (row["signer_name"], row["signer_job_title"]) for row in rows}


@pytest.fixture
def upgraded() -> Iterator[tuple[str, Config]]:
    with temporary_database("0090") as (database_name, alembic_config):
        dsn = database_dsn(database_name)
        asyncio.run(_seed(dsn))
        command.upgrade(alembic_config, "0091")
        yield dsn, alembic_config


def test_signed_rows_get_names_and_titles(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    assert _snapshots(dsn) == {
        _AUTHOR: ("Айгуль Автор", None),
        _SIGNER: ("Финансовый директор", "Финансовый директор"),
        _WAITING: (None, None),
    }


def test_old_image_rows_then_downgrade_and_back(upgraded: tuple[str, Config]) -> None:
    dsn, alembic_config = upgraded
    late = uuid.UUID("00000000-0000-4000-8000-000000009106")
    asyncio.run(
        _execute(
            dsn,
            *_member(late, "Ерлан Поздний", None),
            _signature(late, "signer", signed=False),
            (
                "INSERT INTO staff_action_log (id, tenant_id, occurred_at, actor_user_id,"
                " action, with_note) VALUES ($1, $2, $3, $4, 'stay_checked_in', false)",
                (uuid.uuid4(), _TENANT_ID, _NOW, _SIGNER),
            ),
        )
    )
    assert _snapshots(dsn)[late] == (None, None)
    command.downgrade(alembic_config, "0090")
    command.upgrade(alembic_config, "0091")
    assert _snapshots(dsn)[_SIGNER] == ("Финансовый директор", "Финансовый директор")
    journal = asyncio.run(
        _fetch(dsn, "SELECT subject_user_id, subject_name, subject_name_to FROM staff_action_log")
    )
    assert [tuple(row) for row in journal] == [(None, None, None)]
