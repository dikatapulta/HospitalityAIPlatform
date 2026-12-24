"""Маршруты «Провести по шагам» против самих страниц (spec 0094 §12, #1780).

Для каждого маршрута и уровня, которому он открыт (правило его страницы каталога): страница
каждого шага отвечает 200 и в ней есть элемент `data-hint` шага. Иначе плашка вела бы на 404
или на страницу без кнопки. Шаг `optional` — ровно тот, чьего элемента у отеля может не быть:
при выключенном ознакомлении его нет, остальные есть. Уровни и вход — как у теста каталога.
"""

# ruff: noqa: F811

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from hospitality.ai.staff_help import catalog, tours
from hospitality.platform.config import store_tenant_config
from hospitality.platform.models import StaffRole, TenantMembership
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_staff_help_catalog import (
    _BASE,
    HOME,
    _enter,
    browsers,  # noqa: F401
    push_and_key,  # noqa: F401
)
from tests.test_staff_auth import create_staff_user, unique_login


async def _signer(hotel: PortalHotel) -> None:
    """Коллега с этапом подписи: без него вместо «Кто подписывает» — «этапы не настроены»."""
    user_id = await create_staff_user(
        unique_login(), tenant_id=hotel.tenant_id, role=StaffRole.SENIOR
    )
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership).where(TenantMembership.user_id == user_id).values(memo_stage=1)
        )


@pytest.mark.usefixtures("push_and_key")
@pytest.mark.parametrize("acks", [True, False], ids=["acks_on", "acks_off"])
async def test_each_step_element_is_on_its_page(
    portal_hotel: PortalHotel, browsers: dict[str, AsyncClient], acks: bool
) -> None:
    config = _BASE.model_copy(update={"memo_acknowledgements_enabled": acks})
    async with platform_session_scope() as session:
        await store_tenant_config(session, portal_hotel.tenant_id, config)
    await _signer(portal_hotel)
    mismatches = []
    opened = 0
    for level, client in browsers.items():
        staff = await _enter(client, portal_hotel, level)
        for tour in tours.TOURS:
            with tenant_context(portal_hotel.tenant_id):
                if not await catalog.is_open(catalog.PAGES[tour.page], staff, config):
                    continue
            opened += 1
            for step in tour.steps:
                response = await client.get(f"{HOME}/{step.path}" if step.path else HOME)
                shown = response.status_code == 200 and f'data-hint="{step.hint}"' in response.text
                if shown != (acks or not step.optional):
                    mismatches.append((level, tour.key, step.hint, response.status_code))
    assert mismatches == []
    assert opened >= len(tours.TOURS)


def test_catalog_keys_and_steps_are_well_formed() -> None:
    keys = [tour.key for tour in tours.TOURS]
    assert len(keys) == len(set(keys))
    for tour in tours.TOURS:
        assert tour.page in catalog.PAGES, tour.key
        assert tour.steps and not tour.steps[0].optional, tour.key
        for step in tour.steps:
            assert step.hint.replace("-", "").isalnum() and step.hint == step.hint.lower()
            assert step.text.endswith(".") and len(step.text) <= 200, step.hint


def test_tour_is_offered_only_where_its_page_is() -> None:
    assert [tour.key for tour in tours.hotel_tours(_BASE)] == ["memo_write"]
    assert tours.hotel_tours(_BASE.model_copy(update={"memos_enabled": False})) == []
    memo_new = catalog.PAGES["memo_new"]
    assert tours.open_tour("memo_write", [memo_new]) is tours.TOURS_BY_KEY["memo_write"]
    assert tours.open_tour("memo_write", [catalog.PAGES["push"]]) is None
    assert tours.open_tour(None, [memo_new]) is None
