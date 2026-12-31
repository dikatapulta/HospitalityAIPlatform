"""Миграция 0170 — доработка любой записки (spec 0095 §5.2, #1957).

Канон `test_migration_0099`: БД до `0169`, записка о возврате с редакцией и вложением прежнего
образа, шаг вперёд — вложение из редакции 1, редакция без заголовка и списка файлов; затем записки,
которых старый образ не прочтёт, шаг назад (удаляются они и только они) и снова вперёд.
Подтверждённую строку утверждающего база не меняет и не удаляет.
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

_TENANT_ID = uuid.UUID("00000000-0000-4000-8000-000000017001")
_USER = uuid.UUID("00000000-0000-4000-8000-000000017002")
_OLD, _PLAIN, _TITLED, _ASKED, _REVISING, _STAGED = (
    uuid.UUID(f"00000000-0000-4000-8000-0000000170{number}") for number in range(11, 17)
)
_NOW = datetime.now(UTC)

type Statement = tuple[str, tuple[object, ...]]


async def _execute(dsn: str, *statements: Statement) -> None:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        for sql, args in statements:
            await connection.execute(sql, *args)
    finally:
        await connection.close()


async def _fetch(dsn: str, sql: str) -> list[tuple[object, ...]]:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        return [tuple(row) for row in await connection.fetch(sql)]
    finally:
        await connection.close()


def _memo(memo_id: uuid.UUID, template: str, status: str = "signing") -> Statement:
    return (
        "INSERT INTO memos (id, tenant_id, kind, template_key, author_id, title_ciphertext,"
        " body_ciphertext, status, created_at, updated_at, sent_at) VALUES ($1, $2, 'memo', $3,"
        " $4, '\\x00', '\\x00', $5, $6, $6, $6)",
        (memo_id, _TENANT_ID, template, _USER, status, _NOW),
    )


def _revision(memo_id: uuid.UUID, columns: str = "", values: str = "") -> Statement:
    return (
        "INSERT INTO memo_revisions (id, tenant_id, memo_id, number, body_ciphertext,"
        " content_hash_ciphertext, editor_id, method, proof_ciphertext, editor_name, created_at"
        f"{columns}) VALUES ($1, $2, $3, 2, '\\x00', '\\x00', $4, 'password', '\\x00', 'Автор', $5"
        f"{values})",
        (uuid.uuid4(), _TENANT_ID, memo_id, _USER, _NOW),
    )


def _attachment(memo_id: uuid.UUID, columns: str = "", values: str = "") -> Statement:
    return (
        "INSERT INTO memo_attachments (id, tenant_id, memo_id, position, file_id, name_ciphertext,"
        f" size_bytes, created_at{columns}) VALUES ($1, $2, $3, 1, $4, '\\x00', 1, $5{values})",
        (uuid.uuid4(), _TENANT_ID, memo_id, uuid.uuid4(), _NOW),
    )


_APPROVAL = (
    "INSERT INTO memo_revision_approvals (id, tenant_id, memo_id, user_id, revision, requested_at,"
    " signed_at) VALUES ($1, $2, $3, $4, 2, $5, $5)",
    (uuid.uuid4(), _TENANT_ID, _ASKED, _USER, _NOW),
)
_MEMOS = "SELECT id FROM memos ORDER BY id"
_FILES = "SELECT memo_id FROM memo_attachments ORDER BY memo_id"


@pytest.fixture
def upgraded() -> Iterator[tuple[str, Config]]:
    with temporary_database("0169") as (database_name, alembic_config):
        dsn = database_dsn(database_name)
        asyncio.run(
            _execute(
                dsn,
                (
                    "INSERT INTO tenants (id, slug, name, created_at, updated_at)"
                    " VALUES ($1, 'hotel-0170', 'Hotel 0170', $2, $2)",
                    (_TENANT_ID, _NOW),
                ),
                (
                    "INSERT INTO users (id, display_name, status, is_platform_admin,"
                    " created_at, updated_at) VALUES ($1, 'Автор', 'active', false, $2, $2)",
                    (_USER, _NOW),
                ),
                _memo(_OLD, "deposit_refund"),
                _revision(_OLD, ", deposit_ciphertext", ", '\\x00'"),
                _attachment(_OLD),
            )
        )
        command.upgrade(alembic_config, "0170")
        yield dsn, alembic_config


def test_old_rows_read_as_before(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    revisions = "SELECT title_ciphertext, attachment_ids FROM memo_revisions"
    assert asyncio.run(_fetch(dsn, revisions)) == [(None, None)]
    files = "SELECT revision, staged_by_id FROM memo_attachments"
    assert asyncio.run(_fetch(dsn, files)) == [(1, None)]


def test_confirmed_approval_is_immutable(upgraded: tuple[str, Config]) -> None:
    dsn, _ = upgraded
    asyncio.run(_execute(dsn, _memo(_ASKED, "purchase"), _APPROVAL))
    for statement in (
        "UPDATE memo_revision_approvals SET revision = 3",
        "DELETE FROM memo_revision_approvals",
    ):
        with pytest.raises(asyncpg.IntegrityConstraintViolationError):
            asyncio.run(_execute(dsn, (statement, ())))
    # Записка уходит по сроку хранения вместе со строкой.
    asyncio.run(_execute(dsn, ("DELETE FROM memos WHERE id = $1", (_ASKED,))))
    assert asyncio.run(_fetch(dsn, "SELECT id FROM memo_revision_approvals")) == []


def test_downgrade_drops_what_the_old_code_cannot_read(upgraded: tuple[str, Config]) -> None:
    dsn, alembic_config = upgraded
    asyncio.run(
        _execute(
            dsn,
            _memo(_PLAIN, "purchase"),
            _revision(_PLAIN),  # редакция без полей возврата
            _memo(_TITLED, "deposit_refund"),
            _revision(_TITLED, ", deposit_ciphertext, title_ciphertext", ", '\\x00', '\\x00'"),
            _memo(_ASKED, "deposit_refund"),
            _APPROVAL,
            _memo(_REVISING, "purchase", "revising"),
            _memo(_STAGED, "deposit_refund"),
            _attachment(_STAGED),
            _attachment(_STAGED, ", staged_by_id", f", '{_USER}'"),  # место то же, но не сдан
        )
    )
    assert len(asyncio.run(_fetch(dsn, _FILES))) == 3
    command.downgrade(alembic_config, "0169")
    assert asyncio.run(_fetch(dsn, _MEMOS)) == [(_OLD,), (_STAGED,)]
    assert asyncio.run(_fetch(dsn, _FILES)) == [(_OLD,), (_STAGED,)]
    command.upgrade(alembic_config, "0170")
    assert asyncio.run(_fetch(dsn, _MEMOS)) == [(_OLD,), (_STAGED,)]
