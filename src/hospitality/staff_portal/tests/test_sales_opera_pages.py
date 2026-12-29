"""Opera в «Продажах» на экране (spec 0100 §2, #1522): менеджер видит блок на даты группы, отмечает
«Придержка в Opera» кнопкой, карточка называет расхождения и свободные номера по ночам; «Обзор»
показывает выручку по сегментам и сверку с планом. Нет отчёта — нет и блоков.

Fake-адаптер — в порту процесса (`create_app`), кабинету он не виден: тест правит его через
протокол `OperaJournal` (канон `modules/sales/tests/conftest.MailboxJournal`)."""

# ruff: noqa: F811

from __future__ import annotations

import html
import json
import re
import uuid
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, cast

from httpx import AsyncClient

from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.config_schema import PmsSource
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.ports.pms import PmsPort, pms_or_none
from hospitality.shared.ports.pms_sales import (
    PmsBlock,
    PmsBlockRoomType,
    PmsProductionRow,
    PmsRoomTypeNight,
)
from hospitality.staff_portal import sales_group, sales_pms_view
from hospitality.staff_portal.tests.conftest import PortalHotel, submit_login
from hospitality.staff_portal.tests.test_sales_pages import (
    ACCESS,
    API,
    SALES,
    SAME_ORIGIN,
    _post,
)

RULES = {
    "pms_room_types": [{"code": "STD", "label": "Стандарт"}],
    "pms_hold_statuses": ["DEF"],
    "pms_segments": [{"code": "GRP", "label": "Группы", "in_plan": True}],
}


class OperaJournal(PmsPort, Protocol):
    def set_blocks(
        self, tenant_id: uuid.UUID, blocks: Sequence[PmsBlock], *, taken_at: datetime | None = None
    ) -> object: ...

    def set_availability_by_type(
        self, tenant_id: uuid.UUID, rows: Sequence[PmsRoomTypeNight]
    ) -> object: ...

    def set_production(
        self,
        tenant_id: uuid.UUID,
        rows: Sequence[PmsProductionRow],
        *,
        taken_at: datetime | None = None,
    ) -> object: ...


async def _opera_hotel(
    client: AsyncClient, hotel: PortalHotel, *, pms_source: PmsSource = "opera_report"
) -> OperaJournal:
    """Отель с приёмом Opera; вошедший менеджер — ещё и руководитель отдела номеров."""
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            hotel.tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                pms_source=pms_source,
                sales_enabled=True,
                sales=SalesConfig.model_validate(RULES),
            ),
        )
    await submit_login(client, hotel.login)
    head = {"access": "rooms_head"}
    assert (await _post(client, ACCESS.format(hotel.user_id), head))[0] == 200
    return cast(OperaJournal, pms_or_none())


async def _group(client: AsyncClient, start: date) -> tuple[str, str]:
    created = await client.post(
        f"{API}/inquiries",
        json={
            "department": "rooms",
            "source": "phone",
            "summary": "Группа на конференцию",
            "rooms_count": 30,
            "check_in": start.isoformat(),
            "check_out": (start + timedelta(days=2)).isoformat(),
        },
        headers=SAME_ORIGIN,
    )
    body = created.json()
    line = {"kind": "room", "room_type": "Стандарт", "rooms": 30, "price": "25000"}
    dates = {
        "check_in": start.isoformat(),
        "check_out": (start + timedelta(days=2)).isoformat(),
    }
    path = f"{API}/inquiries/{body['id']}"
    assert (await _post(client, f"{path}/quote", {"lines": [{**line, **dates}]}))[0] == 200
    return body["href"], path


def _text(page: str) -> str:
    """Видимый текст страницы: без тегов, с раскрытыми сущностями, пробелы — обычные."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


async def test_group_card_offers_the_block_marks_it_and_names_differences(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    opera = await _opera_hotel(client, portal_hotel)
    start = utc_now().date() + timedelta(days=30)
    href, path = await _group(client, start)
    page = _text((await client.get(href)).text)
    assert sales_pms_view.BLOCK_TITLE not in page  # отчёта ещё не было
    assert sales_group.HOTEL_UNKNOWN in page

    code = "O'NEIL <0410>"  # код набирает человек: в разметке и в JSON кнопки он экранирован
    room_types = (PmsBlockRoomType(room_type="STD", rooms=28, picked_up=22),)
    block = PmsBlock(code, start, start + timedelta(days=2), "DEF", None, room_types)
    opera.set_blocks(portal_hotel.tenant_id, [block])
    opera.set_availability_by_type(
        portal_hotel.tenant_id,
        [PmsRoomTypeNight(start, "STD", 14), PmsRoomTypeNight(start + timedelta(days=1), "STD", 0)],
    )
    raw = (await client.get(href)).text
    page = _text(raw)
    assert sales_pms_view.CANDIDATES in page and "номеров 28" in page
    assert sales_pms_view.TRAINING in page
    assert "30 / 14" in page and "30 / 0" in page and sales_pms_view.NIGHTS_SHORT in page
    assert sales_group.HOTEL_UNKNOWN not in page
    assert "<0410>" not in raw

    found = re.search(r"data-payload='([^']*opera_block[^']*)'", raw)
    assert found is not None
    payload: dict[str, Any] = json.loads(html.unescape(found.group(1)))
    assert payload == {"key": "opera_block", "value": code}
    assert await _post(client, f"{path}/milestones", payload) == (200, None)

    page = _text((await client.get(href)).text)
    assert sales_pms_view.CANDIDATES not in page
    assert "Стандарт: в Opera 28, в расчёте 30." in page
    assert "Подобрано 22 из 28" in page
    # Свой блок держит 28: сверх него нужно 2, свободно 14 и 0.
    assert page.count(sales_pms_view.NIGHTS_SHORT) == 1

    opera.set_blocks(portal_hotel.tenant_id, [], taken_at=utc_now() - timedelta(hours=9))
    page = _text((await client.get(href)).text)
    assert "нет в отчёте Opera" in page and "не обновлялся с" in page


async def test_overview_shows_revenue_by_segment_and_the_plan(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    opera = await _opera_hotel(client, portal_hotel)
    month = (utc_now().date().replace(day=1) - timedelta(days=1)).replace(day=1)
    url = f"{SALES}/overview?department=rooms&month={month:%Y-%m}"
    assert sales_pms_view.PRODUCTION_TITLE not in _text((await client.get(url)).text)

    rows = [
        PmsProductionRow(month, "GRP", "TA", "Agency <One>", 60, Decimal(1_200_000)),
        PmsProductionRow(month, "IND", "WEB", None, 240, Decimal(4_800_000)),
    ]
    rows += [
        PmsProductionRow(month, "COR", "TEL", f"Company {n:02}", 1, Decimal(1_000 - n))
        for n in range(12)
    ]
    opera.set_production(portal_hotel.tenant_id, rows)
    plan = {
        "user_id": str(portal_hotel.user_id),
        "department": "rooms",
        "month": month.isoformat(),
        "amount": "2400000",
    }
    assert (await _post(client, f"{API}/targets", plan))[0] == 200

    raw = (await client.get(url)).text
    page = _text(raw)
    assert sales_pms_view.PRODUCTION_TITLE in page and "Весь отель: 312 ночей" in page
    assert "Сегменты отдела (Группы) по Opera: 1 200 000 ₸ — 50 % плана" in page
    assert sales_pms_view.NO_COMPANY in page and "Agency <One>" in page
    assert "Agency <One>" not in raw
    # Десять компаний строками (частные лица — одна из них), остальные — одной суммой.
    assert "Остальные: 4" in page
    assert sales_pms_view.MONTH_GOES_ON not in page

    empty = _text((await client.get(f"{SALES}/overview?department=rooms&month=2020-01")).text)
    assert sales_pms_view.NOT_COVERED in empty


async def test_hotel_that_switched_opera_off_sees_no_opera_data(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    opera = await _opera_hotel(client, portal_hotel, pms_source="manual")
    month = utc_now().date().replace(day=1)
    opera.set_production(
        portal_hotel.tenant_id, [PmsProductionRow(month, "GRP", "TA", None, 1, Decimal(1))]
    )
    opera.set_blocks(portal_hotel.tenant_id, [])
    start = utc_now().date() + timedelta(days=30)
    href, _ = await _group(client, start)

    assert sales_pms_view.BLOCK_TITLE not in _text((await client.get(href)).text)
    page = _text((await client.get(f"{SALES}/overview?department=rooms")).text)
    assert sales_pms_view.PRODUCTION_TITLE not in page
