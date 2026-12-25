"""Листки по брони на странице «Заселение» (spec 0101 §5, §10 «Листок», #1552).

Пачка печатает заезды дня без бумажной ссылки и не гасит ссылку письма; повторная печать
гасит прежнюю бумажную; поиск по последним знакам с двумя совпадениями не печатает наугад;
карточка проживания говорит о входе по листку; выключено — блока нет, маршруты 404.
Тест на верхнем уровне: Fake PMS живёт в `integrations/`, как у `test_pms_cabinet.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select

from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.api import ArrivalEntryOutcome, LinkDelivery
from hospitality.modules.prearrival.models import ArrivalInvite, ArrivalLink
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.ports.pms import pms_or_none, set_pms
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import arrival_slip_sheets, arrival_slips
from hospitality.staff_portal.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    HOTEL_SLUG,
    PortalHotel,
    _fake_rate_limit,
    client,
    portal_hotel,
    submit_login,
)
from tests.prearrival_hotel import check_in_booking, invite_links, invites, issue, report, today
from tests.test_staff_auth import RECEPTION, create_staff_user, unique_login

CHECKIN = f"/staff/{HOTEL_SLUG}/checkin"
_BOOKING = re.compile(r"Booking ([^<]+)</p>")


@pytest.fixture
def pms(client: AsyncClient) -> Iterator[FakePmsAdapter]:
    """Fake-адаптер в порту — после `client`: `create_app` кладёт свой адаптер."""
    previous = pms_or_none()
    adapter = FakePmsAdapter()
    set_pms(adapter)
    try:
        yield adapter
    finally:
        if previous is not None:
            set_pms(previous)


async def _configure(tenant_id: uuid.UUID, *, links: bool) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig.model_validate(
                {
                    "profile": HotelProfile(city="Almaty", country_code="KZ"),
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "pms_source": "opera_report",
                    "prearrival": {"links_enabled": links},
                }
            ),
        )


@pytest.fixture
async def desk(portal_hotel: PortalHotel, client: AsyncClient) -> uuid.UUID:
    """Отель со ссылками заезда и вошедший ресепшен."""
    await _configure(portal_hotel.tenant_id, links=True)
    login = unique_login()
    await create_staff_user(
        login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF, service_keys=RECEPTION
    )
    await submit_login(client, login)
    return portal_hotel.tenant_id


async def _enter(hotel: uuid.UUID, token: str, room: str) -> ArrivalEntryOutcome:
    with tenant_context(hotel):
        result = await prearrival_api.enter_by_arrival_link(
            prearrival_api.ArrivalLinkEntry(
                token=token,
                room_number=room,
                identity_external_id=str(uuid.uuid4()),
                consent_version="1.0",
            )
        )
    return result.outcome


async def _live_links(hotel: uuid.UUID, booking_ref: str) -> list[LinkDelivery]:
    links = await invite_links(hotel, (await invites(hotel))[booking_ref].id)
    return [link.delivered_via for link in links if link.revoked_at is None]


def _slips(page: Response) -> list[str]:
    assert page.status_code == 200, page.text
    return _BOOKING.findall(page.text)


async def test_day_pack_prints_todays_arrivals_without_a_paper_link(
    client: AsyncClient, pms: FakePmsAdapter, desk: uuid.UUID
) -> None:
    day = today()
    await report(
        pms,
        desk,
        ("30", day),
        ("10", day),
        ("20", day),
        ("40", day + timedelta(days=1)),
        ("5", day),
    )
    await issue(desk, "10", LinkDelivery.EMAIL)
    await issue(desk, "20", LinkDelivery.PAPER)  # листок уже есть
    await check_in_booking(pms, desk, "305", "5")  # уже заселён — листок из карточки
    await prearrival_api.sync_arrivals_from_pms()
    page = await client.get(CHECKIN)
    assert "Листки на сегодня — 2<" in page.text

    printed = await client.post(f"{CHECKIN}/slips")

    assert _slips(printed) == ["10", "30"]  # по порядку номеров брони
    assert printed.text.count("<svg") >= 2 and "/staff/static/arrival_slips.js" in printed.text
    assert sorted(await _live_links(desk, "10")) == [LinkDelivery.EMAIL, LinkDelivery.PAPER]
    assert await _live_links(desk, "30") == [LinkDelivery.PAPER]
    assert await _live_links(desk, "40") == []
    # Второе нажатие тех же листков не печатает.
    again = await client.post(f"{CHECKIN}/slips")
    assert _slips(again) == [] and arrival_slips.NOTHING_TO_PRINT in again.text


async def test_two_desks_do_not_print_the_same_pack_twice(
    pms: FakePmsAdapter, desk: uuid.UUID
) -> None:
    """Первая печать ещё не закончила запись: вторая ждёт её и видит уже выпущенные листки."""
    await report(pms, desk, ("101", today()), ("102", today()))
    with tenant_context(desk):
        async with session_scope() as first_desk:
            locked = await first_desk.scalars(select(ArrivalInvite).with_for_update())
            for invite in locked:
                first_desk.add(
                    ArrivalLink(
                        invite_id=invite.id,
                        token_hash=prearrival_api.hash_arrival_token(invite.booking_ref),
                        delivered_via=LinkDelivery.PAPER,
                    )
                )
            second_desk = asyncio.create_task(prearrival_api.issue_day_slips())
            await asyncio.sleep(0.5)
            assert not second_desk.done()

        assert await second_desk == []


async def test_sheets_hold_twelve_slips_in_order(pms: FakePmsAdapter, desk: uuid.UUID) -> None:
    slips = [
        prearrival_api.ArrivalSlip(booking_ref=str(n), arrival_date=today(), token=f"t{n}")
        for n in range(13)
    ]

    context = await arrival_slip_sheets.sheets_context(slips, tenant_slug=HOTEL_SLUG)

    assert [len(sheet) for sheet in context["sheets"]] == [12, 1]
    assert [card["booking_ref"] for sheet in context["sheets"] for card in sheet] == [
        str(n) for n in range(13)
    ]


async def test_slip_by_last_digits_revokes_the_previous_paper_only(
    client: AsyncClient, pms: FakePmsAdapter, desk: uuid.UUID
) -> None:
    await report(pms, desk, ("770123", today()), ("770999", today()))
    email = await issue(desk, "770123", LinkDelivery.EMAIL)
    old_paper = await issue(desk, "770123", LinkDelivery.PAPER)

    assert _slips(await client.post(f"{CHECKIN}/slip", data={"booking": " 0123 "})) == ["770123"]

    assert sorted(await _live_links(desk, "770123")) == [LinkDelivery.EMAIL, LinkDelivery.PAPER]
    assert await _live_links(desk, "770999") == []
    await check_in_booking(pms, desk, "305", "770123")
    assert await _enter(desk, old_paper, "305") is ArrivalEntryOutcome.EXPIRED
    assert await _enter(desk, email, "305") is ArrivalEntryOutcome.OK


async def test_two_matches_ask_to_choose_and_print_nothing(
    client: AsyncClient, pms: FakePmsAdapter, desk: uuid.UUID
) -> None:
    """Полный номер одной брони — конец номера другой: выбирает человек, а не программа."""
    await report(pms, desk, ("0123", today()), ("990123", today() + timedelta(days=1)))

    page = await client.post(f"{CHECKIN}/slip", data={"booking": "0123"})

    assert _slips(page) == [] and arrival_slips.CHOOSE_BOOKING in page.text
    assert "Бронь 0123<" in page.text and "Бронь 990123<" in page.text
    assert await _live_links(desk, "0123") == await _live_links(desk, "990123") == []
    chosen = str((await invites(desk))["990123"].id)
    assert _slips(await client.post(f"{CHECKIN}/slip", data={"invite_id": chosen})) == ["990123"]


@pytest.mark.parametrize(
    ("booking", "message"),
    [
        ("", arrival_slips.EMPTY_BOOKING),
        ("404404", arrival_slips.BOOKING_NOT_FOUND),
        ("%", arrival_slips.BOOKING_NOT_FOUND),  # знаки шаблона LIKE — просто знаки
    ],
)
async def test_search_without_a_match_says_why(
    client: AsyncClient, pms: FakePmsAdapter, desk: uuid.UUID, booking: str, message: str
) -> None:
    await report(pms, desk, ("770123", today()))

    page = await client.post(f"{CHECKIN}/slip", data={"booking": booking})

    assert page.status_code == 422 and message in page.text
    assert await _live_links(desk, "770123") == []


async def test_booking_cancelled_while_choosing_prints_nothing(
    client: AsyncClient, pms: FakePmsAdapter, desk: uuid.UUID
) -> None:
    page = await client.post(f"{CHECKIN}/slip", data={"invite_id": str(uuid.uuid4())})
    assert page.status_code == 422 and arrival_slips.BOOKING_NOT_FOUND in page.text


async def test_stay_card_says_guest_entered_by_the_slip(
    client: AsyncClient, pms: FakePmsAdapter, desk: uuid.UUID
) -> None:
    await report(pms, desk, ("770123", today()))
    token = await issue(desk, "770123", LinkDelivery.PAPER)
    await check_in_booking(pms, desk, "305", "770123")
    with tenant_context(desk):
        stay = await guests_api.find_active_stay("305")
    assert stay is not None and stay.pms_booking_ref == "770123"
    note = "Гость вошёл по листку брони"
    assert note not in (await client.get(f"{CHECKIN}?room=305")).text

    assert await _enter(desk, token, "305") is ArrivalEntryOutcome.OK

    assert note in (await client.get(f"{CHECKIN}?room=305")).text


async def test_disabled_links_hide_the_panel_and_close_the_routes(
    client: AsyncClient, pms: FakePmsAdapter, portal_hotel: PortalHotel
) -> None:
    await _configure(portal_hotel.tenant_id, links=False)
    await submit_login(client, portal_hotel.login)

    assert "Листки по броням" not in (await client.get(CHECKIN)).text
    for path, data in (("slips", {}), ("slip", {"booking": "1"})):
        refused = await client.post(f"{CHECKIN}/{path}", data=data)
        assert refused.status_code == 404
        assert refused.json()["error"]["code"] == "ERR-PREARRIVAL-003"


async def test_only_reception_and_manager_print(
    client: AsyncClient, pms: FakePmsAdapter, portal_hotel: PortalHotel
) -> None:
    await _configure(portal_hotel.tenant_id, links=True)
    await report(pms, portal_hotel.tenant_id, ("770123", today()))
    for path in ("slips", "slip"):
        assert (await client.post(f"{CHECKIN}/{path}")).status_code == 303
    login = unique_login()
    await create_staff_user(login, tenant_id=portal_hotel.tenant_id, role=StaffRole.STAFF)
    await submit_login(client, login)
    for path in ("slips", "slip"):
        response = await client.post(f"{CHECKIN}/{path}", data={"booking": "770123"})
        assert response.status_code == 403 and "Нет доступа" in response.text
    foreign = {"origin": "https://evil.example"}
    assert (await client.post(f"{CHECKIN}/slips", headers=foreign)).status_code == 403
    assert await _live_links(portal_hotel.tenant_id, "770123") == []
