"""«Выгрузка за период» на вкладке «Архив» (spec 0088 §3.1, §9; #1396).

Блок есть только с флагом отеля; файл — тот же, что у месяца, с заголовком периода и строкой
отбора; журнал во вкладке, строка на карточке вошедшей записки; суперадмин — пуш менеджерам
с периодом; пустой отбор — отказ до подтверждения.
"""

# ruff: noqa: F811

from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import quote

from httpx import AsyncClient, Response

from hospitality.platform.config import mutate_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import memos_archive_file, memos_selection
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_archive import (
    ARCHIVE,
    _decided,
    _files,
    _people,
)
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    RecordingPush,
    _phone,
    _pushes,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from hospitality.staff_portal.tests.test_superadmin_pages import _superadmin_session
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import PASSWORD

MARCH_ALL = {"kind": "archive", "start": "2026-03-01", "end": "2026-03-31"}
PERIOD = "01.03.2026 — 31.03.2026"


async def _enable(hotel: PortalHotel) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            hotel.tenant_id,
            lambda config: config.model_copy(update={"memo_archive_selection_enabled": True}),
        )


async def _begin(client: AsyncClient, intent: dict[str, Any]) -> Response:
    return await client.post(
        f"{API}/archive/selection/begin", json={"intent": intent}, headers=SAME_ORIGIN
    )


async def _download(client: AsyncClient, intent: dict[str, Any]) -> Response:
    begun = await _begin(client, intent)
    assert begun.status_code == 200, begun.text
    return await client.post(
        f"{API}/archive/selection/complete",
        json={"intent": intent, "challenge_id": begun.json()["challenge_id"], "password": PASSWORD},
        headers=SAME_ORIGIN,
    )


async def test_block_is_there_only_with_the_flag(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    _, boss_id, _ = await _people(stand, portal_hotel)
    await _decided(stand, portal_hotel, boss_id)
    keeper = stand["stranger"]
    assert memos_selection.TITLE not in (await keeper.get(ARCHIVE)).text
    refused = await _begin(keeper, MARCH_ALL)
    assert refused.status_code == 422
    assert refused.json()["error"]["details"][0]["reason"] == "disabled"

    await _enable(portal_hotel)
    page = (await keeper.get(ARCHIVE)).text
    assert page.index(memos_selection.TITLE) < page.index("Март 2026")
    for expected in (
        'name="service_key"',
        '<option value="-">Свободная форма</option>',
        '<option value="purchase">',
        '<option value="rejected">Отказ</option>',
        'data-msg-archive-empty="',
        memos_selection.BUTTON,
    ):
        assert expected in page, expected
    assert '<option value="signing">' not in page


async def test_keeper_downloads_a_selection_and_the_participant_sees_it(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    _, boss_id, _ = await _people(stand, portal_hotel)
    memo_id = await _decided(stand, portal_hotel, boss_id)
    await _enable(portal_hotel)
    keeper, author = stand["stranger"], stand["author"]

    empty = await _begin(keeper, {**MARCH_ALL, "status": "rejected"})
    assert empty.status_code == 422
    assert empty.json()["error"]["details"][0]["reason"] == "empty"

    response = await _download(keeper, {**MARCH_ALL, "status": "approved"})
    files = _files(response)
    disposition = response.headers["content-disposition"]
    assert quote("выгрузка-записок-2026-03-01-2026-03-31.zip") in disposition
    digest = hashlib.sha256(response.content).hexdigest()
    assert response.headers["x-archive-sha256"] == digest
    register = files[memos_archive_file.REGISTER_HTML].decode()
    assert f"Выгрузка служебных записок за {PERIOD}" in register
    assert "Отбор: статус «Согласовано»." in register
    [sheet] = [files[name].decode() for name in files if name.startswith("записки/")]
    assert f"Из выгрузки архива отеля за {PERIOD}." in sheet

    page = (await keeper.get(ARCHIVE)).text
    line = f"{PERIOD} · статус «Согласовано». Скачал(а) Хадиша Хранитель"
    assert line in page and digest in page
    card = (await author.get(f"{MEMOS}/{memo_id}")).text
    expected = f"В выгрузке архива отеля за {PERIOD}, скачал(а) Хадиша Хранитель — подтверждено"
    assert expected in card
    assert "В архиве отеля за март 2026" not in card


async def test_superadmin_selection_tells_the_managers(
    stand: dict[str, AsyncClient],
    client: AsyncClient,
    portal_hotel: PortalHotel,
    fake_push: RecordingPush,
) -> None:
    _, boss_id, _ = await _people(stand, portal_hotel)
    await _decided(stand, portal_hotel, boss_id)
    await _enable(portal_hotel)
    phone = await _phone(portal_hotel.tenant_id, portal_hotel.user_id)
    await _superadmin_session(client, portal_hotel)
    _files(await _download(client, MARCH_ALL))
    [push] = _pushes(fake_push, phone)
    assert push["body"] == f"Суперадмин скачал выгрузку записок за {PERIOD}"
    assert push["url"] == MEMOS
