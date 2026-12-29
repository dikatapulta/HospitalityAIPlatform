"""Пауза «Проверить» уведомления (#1744, spec 0050 §5).

Сервер шлёт проверочное уведомление через `TEST_DELAY_SECONDS` после нажатия:
сотрудник успевает погасить экран и видит, доходит ли оно до заблокированного
телефона. Пауза подменена удержанием, которое тест отпускает сам, — время
подменено, а не прождано. Служба пуша — Fake-адаптер, как в `test_push.py`.
"""

from __future__ import annotations

import asyncio

import anyio
import pytest
from httpx import AsyncClient, Response
from sqlalchemy.pool import QueuePool

from hospitality.platform import staff_push
from hospitality.shared.db import get_engine
from hospitality.shared.ports.web_push import PushOutcome
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel
from hospitality.staff_portal.tests.test_push import (
    API,
    FCM,
    SAME_ORIGIN,
    _fake,
    _login_member,
    _subscribe,
)

HOME = f"/staff/{HOTEL_SLUG}"
PHONE = FCM + "phone"


def _connections_in_use() -> int:
    """Сколько соединений пула занято — замер `tests/test_events.py` (ADR-016)."""
    pool = get_engine().sync_engine.pool
    assert isinstance(pool, QueuePool)
    return pool.checkedout()


class _HeldPause:
    """Пауза, которую отпускает тест; помнит, сколько секунд просили и сколько
    соединений БД было занято, пока она шла."""

    def __init__(self) -> None:
        self.seconds: list[float] = []
        self.connections: list[int] = []
        self.entered = asyncio.Event()
        self.released = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.seconds.append(seconds)
        self.connections.append(_connections_in_use())
        self.entered.set()
        await self.released.wait()


@pytest.fixture
def pause(monkeypatch: pytest.MonkeyPatch) -> _HeldPause:
    held = _HeldPause()
    monkeypatch.setattr(staff_push, "_pause", held)
    return held


def _press_check(client: AsyncClient) -> asyncio.Task[Response]:
    return asyncio.ensure_future(
        client.post(f"{API}/test", json={"endpoint": PHONE}, headers=SAME_ORIGIN)
    )


async def test_check_is_sent_only_after_the_pause(
    client: AsyncClient, portal_hotel: PortalHotel, pause: _HeldPause
) -> None:
    """До паузы отправки нет, после — ровно одна; пауза — без соединения с БД."""
    await _login_member(client, portal_hotel)
    await _subscribe(client, PHONE)
    request = _press_check(client)
    await asyncio.wait_for(pause.entered.wait(), timeout=5)

    assert _fake().sent == []
    assert pause.seconds == [staff_push.TEST_DELAY_SECONDS] == [4]
    assert pause.connections == [0]
    pause.released.set()
    response = await request
    assert response.json() == {"outcome": "delivered"}
    assert len(_fake().sent) == 1


async def test_logout_during_the_pause_sends_nothing(
    client: AsyncClient, portal_hotel: PortalHotel, pause: _HeldPause
) -> None:
    """Подписка читается после паузы: «Выйти» за эти секунды — отправки нет."""
    await _login_member(client, portal_hotel)
    await _subscribe(client, PHONE)
    request = _press_check(client)
    await asyncio.wait_for(pause.entered.wait(), timeout=5)
    deleted = await client.post(
        f"{API}/subscriptions/delete", json={"endpoint": PHONE}, headers=SAME_ORIGIN
    )
    assert deleted.status_code == 204
    pause.released.set()

    assert (await request).json() == {"outcome": "missing"}
    assert _fake().sent == []


async def test_dropped_connection_does_not_cancel_the_check(
    client: AsyncClient, portal_hotel: PortalHotel, pause: _HeldPause
) -> None:
    """Экран погас, соединение оборвалось, обработчик отменён (`task.cancel()`
    asyncio) — уведомление всё равно уходит, отмена поднимается после него."""
    user_id = await _login_member(client, portal_hotel)
    await _subscribe(client, PHONE)
    with tenant_context(portal_hotel.tenant_id):
        handler = asyncio.ensure_future(staff_push.send_test(user_id, PHONE, url=HOME))
    await asyncio.wait_for(pause.entered.wait(), timeout=5)
    handler.cancel()
    await asyncio.sleep(0)
    assert not handler.done()
    pause.released.set()

    with pytest.raises(asyncio.CancelledError):
        await handler
    assert len(_fake().sent) == 1


async def test_cancelled_scope_does_not_cancel_the_check(
    client: AsyncClient, portal_hotel: PortalHotel, pause: _HeldPause
) -> None:
    """Тот же обрыв, когда отменяет scope anyio (так отменяет Starlette)."""
    user_id = await _login_member(client, portal_hotel)
    await _subscribe(client, PHONE)
    outcomes: list[PushOutcome | None] = []

    async def handler() -> None:
        outcomes.append(await staff_push.send_test(user_id, PHONE, url=HOME))

    with tenant_context(portal_hotel.tenant_id):
        async with anyio.create_task_group() as group:
            group.start_soon(handler)
            await asyncio.wait_for(pause.entered.wait(), timeout=5)
            group.cancel_scope.cancel()
            pause.released.set()

    assert outcomes == [PushOutcome.DELIVERED]
    assert len(_fake().sent) == 1
