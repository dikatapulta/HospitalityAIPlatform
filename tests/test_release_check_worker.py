"""Строка «Пульс воркера» проверки сервера после обновления (#1898): ✓ — только новый круг."""

from __future__ import annotations

import asyncio

from sqlalchemy import delete

from hospitality.shared.db import platform_session_scope
from hospitality.shared.heartbeat import WorkerHeartbeat, record_worker_heartbeat
from hospitality.tools.release_check_probes import WORKER, WORKER_WAIT_SECONDS, worker_line
from hospitality.tools.release_check_table import LINE_TIMEOUT_SECONDS, Status


async def test_fresh_pulse_of_the_previous_worker_is_not_ok(canonical_database: None) -> None:
    """Пульс секунду назад, а воркера уже нет: прежний его оставил, новый упал при старте."""
    await record_worker_heartbeat()
    line = await worker_line(wait=0.3, poll=0.05)
    assert (line.name, line.status) == (WORKER, Status.FAIL)
    assert "docker compose logs worker" in line.detail


async def test_migration_row_without_a_worker_is_not_ok(canonical_database: None) -> None:
    line = await worker_line(wait=0.3, poll=0.05)
    assert line.status is Status.FAIL


async def test_round_during_the_check_is_ok(canonical_database: None) -> None:
    await record_worker_heartbeat()
    check = asyncio.create_task(worker_line(wait=30.0, poll=0.05))
    await asyncio.sleep(0.2)
    assert not check.done()  # прежней отметки мало — ждём нового круга
    await record_worker_heartbeat()
    assert (await check).status is Status.OK


async def test_missing_pulse_row_is_not_ok(canonical_database: None) -> None:
    async with platform_session_scope() as session:
        await session.execute(delete(WorkerHeartbeat))
    line = await worker_line(wait=0.0)
    assert line.status is Status.FAIL
    assert "строки пульса нет" in line.detail


def test_wait_ends_before_the_line_timeout() -> None:
    """Иначе вместо причины и шага строка печатала бы «нет ответа за 120 с»."""
    assert WORKER_WAIT_SECONDS < LINE_TIMEOUT_SECONDS
