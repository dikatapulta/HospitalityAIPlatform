"""«Листы QR» раздела «Жалобы» (spec 0119 §7, #1940): лист на место, право — читателя дел."""

from __future__ import annotations

from httpx import AsyncClient

from hospitality.channels.web.complaint import texts
from hospitality.channels.web.complaint.hotel import form_url
from hospitality.staff_portal import checkin
from hospitality.staff_portal.tests.complaint_desk import (
    PAGE,
    PLACES,
    SERVICE_KEY,
    enter,
    open_desk,
    set_complaints,
)
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel

SHEETS = f"{PAGE}/qr"


async def test_sheet_for_every_place(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    await open_desk(portal_hotel)
    spa = {"key": "spa", "names": {"ru": "Бассейн", "en": "Pool"}}
    await set_complaints(portal_hotel.tenant_id, form_enabled=True, places=[*PLACES, spa])
    await enter(client, portal_hotel, SERVICE_KEY)

    assert f'href="{SHEETS}"' in (await client.get(PAGE)).text
    shown = await client.get(SHEETS)

    assert shown.status_code == 200
    for place in ("lift", "spa"):
        assert checkin.qr_svg(form_url(HOTEL_SLUG, place)) in shown.text
    # Одинаковые названия не повторяются, перевода нет — английское.
    assert "Лифт · Lift" in shown.text and "Pool · Бассейн" in shown.text
    assert all(title in shown.text for title in texts.SHEET_TITLE.values())
    assert "data-print-slips" in shown.text


async def test_no_places_says_so_and_prints_nothing(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await open_desk(portal_hotel)
    await set_complaints(portal_hotel.tenant_id, form_enabled=True, places=[])
    await enter(client, portal_hotel, SERVICE_KEY)

    shown = (await client.get(SHEETS)).text
    assert "Мест пока нет" in shown and "data-print-slips" not in shown


async def test_sheets_are_closed_with_the_form_and_for_strangers(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """Форма выключена — лист вёл бы в тупик; ресепшену раздел закрыт целиком."""
    await open_desk(portal_hotel)
    await enter(client, portal_hotel, SERVICE_KEY)
    assert (await client.get(SHEETS)).status_code == 404
    assert SHEETS not in (await client.get(PAGE)).text

    await set_complaints(portal_hotel.tenant_id, form_enabled=True)
    assert (await client.get(SHEETS)).status_code == 200
    await enter(client, portal_hotel, "reception")
    assert (await client.get(SHEETS)).status_code == 404
