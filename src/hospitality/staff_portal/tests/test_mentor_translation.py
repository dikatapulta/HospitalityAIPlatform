"""Вид «Перевод» и отметка «Перевод проверен» в кабинете (spec 0116 §4, §10 PR 1; #1619).

Только менеджеру и только при флаге `mentor_kazakh_enabled`: флаг выключен — ни кнопки, ни
страницы, ни действия; сотрудник черновика перевода не видит. Отметка — по отпечатку открытой
страницы: кодекс сменился — 409 ERR-MENTOR-010; дата позже сегодняшней и пустая должность —
422; CSRF. Модель не зовётся: кодекс загружается без векторов.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid

from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.mentor.tests.test_translations import HEAD, KK
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import mentor_translation
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_mentor import (  # noqa: F401  (фикстура-реимпорт)
    API,
    PAGE,
    Portal,
    _login,
    _mentor_models,
    _post,
    portal,
)

VIEW = f"{PAGE}/codex/translation"
ACTION = "/translation"


async def _hotel(tenant_id: uuid.UUID, *, kazakh: bool = True, body: str = KK) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                mentor_enabled=True,
                mentor_kazakh_enabled=kazakh,
            ),
        )
    with tenant_context(tenant_id):
        await mentor_api.replace_codex(
            [
                mentor_api.CodexFile(name="00.md", text=HEAD),
                mentor_api.CodexFile(name="10.md", text=body),
            ],
            embeddings=None,
            embedding_model=None,
            uploaded_by_user_id=None,
        )


def _digest(page: str, number: str) -> str:
    found = re.search(rf'data-article="{number}" data-digest="([0-9a-f]{{64}})"', page)
    assert found is not None, number
    return found.group(1)


def _mark(number: str, digest: str, **extra: object) -> dict[str, object]:
    return {
        "article_number": number,
        "pair_digest": digest,
        "checked": True,
        "checked_on": "2026-12-24",
        "checker_title": "повар",
        **extra,
    }


async def test_flag_off_hides_view_and_action(portal: Portal, portal_hotel: PortalHotel) -> None:
    await _hotel(portal_hotel.tenant_id, kazakh=False)
    await _login(portal.client, portal_hotel, StaffRole.MANAGER, name="Менеджер")
    codex = (await portal.client.get(f"{PAGE}/codex")).text
    assert mentor_translation.LINK not in codex and "Қонақты" not in codex
    assert (await portal.client.get(VIEW)).status_code == 404
    body = _mark("1", "0" * 64)
    assert (await _post(portal.client, ACTION, body)).status_code == 404


async def test_staff_never_sees_draft_translation(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel, StaffRole.STAFF)
    codex = (await portal.client.get(f"{PAGE}/codex")).text
    assert "Встреча гостя" in codex
    assert "Қонақты" not in codex and mentor_translation.LINK not in codex
    assert (await portal.client.get(VIEW)).status_code == 403
    assert (await _post(portal.client, ACTION, _mark("1", "0" * 64))).status_code == 403


async def test_manager_marks_by_sheet_and_unmarks(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel, StaffRole.MANAGER, name="Менеджер")
    codex = (await portal.client.get(f"{PAGE}/codex")).text
    assert mentor_translation.LINK in codex
    assert "проверено 0 из 4 статей, ждут проверки 3, без перевода 1" in codex

    page = (await portal.client.get(VIEW)).text  # умолчание — «Ждут проверки»
    assert "Қонақты қарсы алу" in page and "Скатерть" not in page and "Багаж" not in page
    digest = _digest(page, "1")
    assert f"Код листа: {mentor_api.short_code(digest)}" in page
    assert mentor_translation.TEXTS["points_differ"].split(" —")[0] in page  # статья 3

    marked = await _post(portal.client, ACTION, _mark("1", digest))
    assert marked.status_code == 200 and marked.json() == {"checked": True}
    checked = (await portal.client.get(f"{VIEW}?show=checked")).text
    assert "Перевод проверен 24.12.2026, повар" in checked
    assert "Счёт" not in checked  # статья 2 ещё ждёт проверки
    codex = (await portal.client.get(f"{PAGE}/codex")).text
    assert "проверено 1 из 4 статей, ждут проверки 2, без перевода 1" in codex

    unmarked = await _post(portal.client, ACTION, {**_mark("1", digest), "checked": False})
    assert unmarked.status_code == 200 and unmarked.json() == {"checked": False}
    assert "Перевод проверен 24.12.2026" not in (await portal.client.get(f"{VIEW}?show=all")).text
    assert (await portal.client.get(f"{VIEW}?show=nope")).status_code == 404


async def test_mark_refuses_stale_page_and_bad_sheet(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    await _hotel(portal_hotel.tenant_id)
    await _login(portal.client, portal_hotel, StaffRole.MANAGER, name="Менеджер")
    digest = _digest((await portal.client.get(VIEW)).text, "1")
    assert (await portal.client.post(f"{API}{ACTION}", json=_mark("1", digest))).status_code == 403
    for bad in (
        _mark("1", digest, checked_on="2099-01-01"),
        _mark("1", digest, checker_title="  "),
        _mark("1", digest, checked_on=None),
        _mark("1", "не отпечаток"),
    ):
        assert (await _post(portal.client, ACTION, bad)).status_code == 422, bad

    await _hotel(portal_hotel.tenant_id, body=KK.replace("оған қарап", "оған қарап тұрып"))
    stale = await _post(portal.client, ACTION, _mark("1", digest))
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == mentor_api.ERR_MENTOR_TRANSLATION_UNAVAILABLE
