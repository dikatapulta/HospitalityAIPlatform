"""Скачивание архива суперадмином видно менеджерам и без пуша (spec 0088 §3, sec#47).

На копии отеля пуш выключен, а у менеджера телефон может быть не подписан: обещанное
отелю «менеджеры узнают о каждом скачивании» держит строка «Журнала изменений». Её пишет
каждое скачивание суперадмином — файл месяца и выгрузка за период; скачивание хранителем
её не пишет.
"""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from hospitality.platform.staff_actions import StaffAction
from hospitality.shared.ports.web_push import set_web_push, web_push_or_none
from hospitality.staff_portal import changes
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_memos_archive import (
    _decided,
    _download,
    _files,
    _people,
)
from hospitality.staff_portal.tests.test_memos_archive_selection import (
    MARCH_ALL,
    _enable,
)
from hospitality.staff_portal.tests.test_memos_archive_selection import (
    _download as _download_selection,
)
from hospitality.staff_portal.tests.test_memos_screens import (
    HOME,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)

CHANGES = f"{HOME}/changes"
ROW = f"<td>{changes.ACTION_LABELS[StaffAction.MEMO_ARCHIVE_SUPERADMIN_EXPORT]}</td>"


@pytest.fixture
def push_off() -> Iterator[None]:
    """Пуш на контуре выключен — как на копии отеля (пустой ключ VAPID)."""
    previous = web_push_or_none()
    set_web_push(None)
    yield
    set_web_push(previous)


@pytest.mark.usefixtures("push_off")
async def test_superadmin_export_is_in_the_managers_journal_without_push(
    app: FastAPI,
    stand: dict[str, AsyncClient],
    client: AsyncClient,
    portal_hotel: PortalHotel,
) -> None:
    _, boss_id, _ = await _people(stand, portal_hotel)
    await _decided(stand, portal_hotel, boss_id)
    await _enable(portal_hotel)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as manager:
        assert (await submit_login(manager, portal_hotel.login)).status_code == 303
        _files(await _download(stand["stranger"]))
        assert ROW not in (await manager.get(CHANGES)).text

        await _superadmin_session(client, portal_hotel)
        _files(await _download(client))
        _files(await _download_selection(client, MARCH_ALL))
        page = await manager.get(CHANGES)
        assert page.status_code == 200
        assert page.text.count(ROW) == 2
