"""Плашка «Гостю не ушло сообщение» (spec 0102 §4.2, #1571): кто видит, слова, «Сообщили гостю».

Строку пишет доставка итога (её путь — `channels/whatsapp/tests/test_push.py`); здесь она
кладётся напрямую. Граница — служба заявки (spec 0045 §5): техник плашку уборки не видит
и снять её не может; менеджер видит весь отель.
"""

from __future__ import annotations

import uuid

from httpx import AsyncClient

from hospitality.channels.common import undelivered
from hospitality.channels.common.guest_push import GuestNoticeKind, UndeliveredReason
from hospitality.modules.requests import api as requests_api
from hospitality.platform.models import StaffRole
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import guest_undelivered_api
from hospitality.staff_portal.tests.conftest import (
    HOTEL_SLUG,
    PortalHotel,
    store_hotel_config,
    submit_login,
)
from hospitality.staff_portal.tests.test_queue import _make_request
from tests.test_staff_auth import create_staff_user, unique_login

HOME = f"/staff/{HOTEL_SLUG}"
SAME_ORIGIN = {"origin": "https://test"}
MARK = "не ушло сообщение в WhatsApp"


async def _closed(
    tenant_id: uuid.UUID,
    summary: str,
    status: requests_api.RequestStatus = requests_api.RequestStatus.DONE,
    *,
    category_key: str = "housekeeping",
    category_name: str = "Уборка",
) -> requests_api.ServiceRequestRead:
    request = await _make_request(
        tenant_id, summary, category_key=category_key, category_name=category_name
    )
    with tenant_context(tenant_id):
        if status is requests_api.RequestStatus.DONE:
            await requests_api.change_request_status(
                request.id, requests_api.RequestStatus.IN_PROGRESS
            )
        return await requests_api.change_request_status(request.id, status)


async def _undelivered(
    tenant_id: uuid.UUID,
    request: requests_api.ServiceRequestRead,
    kind: GuestNoticeKind = GuestNoticeKind.REQUEST_DONE,
    reason: UndeliveredReason = UndeliveredReason.NO_TEMPLATE,
) -> bool:
    with tenant_context(tenant_id):
        return await undelivered.record_undelivered(
            request.id, "whatsapp", kind, reason, key=f"staff:guest_unreachable:{request.id}:{kind}"
        )


def _resolve_url(request_id: uuid.UUID) -> str:
    return f"{HOME}/api/guest-undelivered/{request_id}/resolve"


async def _login(client: AsyncClient, portal_hotel: PortalHotel, *service_keys: str) -> None:
    staff_login = unique_login()
    await create_staff_user(
        staff_login,
        tenant_id=portal_hotel.tenant_id,
        role=StaffRole.STAFF,
        service_keys=service_keys,
    )
    await submit_login(client, staff_login)


async def test_plaque_shown_to_request_service_until_someone_resolves(
    client: AsyncClient, second_client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    await store_hotel_config(portal_hotel.tenant_id)
    towels = await _closed(portal_hotel.tenant_id, "TOWELS-305")
    assert await _undelivered(portal_hotel.tenant_id, towels)
    assert not await _undelivered(portal_hotel.tenant_id, towels)  # повтор события — та же строка

    await _login(client, portal_hotel, "housekeeping")
    page = (await client.get(HOME)).text
    assert (
        f"Гостю комн. 305 {MARK}: заявка #{towels.daily_number} «TOWELS-305» выполнена. "
        "Он не писал больше суток, а шаблона для такого сообщения у отеля нет. "
        "Сообщите гостю иначе — например, позвоните в номер." in page
    )
    assert "Сообщили гостю" in page and "guest_undelivered.js" in page
    # Плашка — на каждой странице отеля, а не только на главной.
    assert MARK in (await client.get(f"{HOME}/requests")).text

    await _login(second_client, portal_hotel, "maintenance")
    assert MARK not in (await second_client.get(HOME)).text
    foreign = await second_client.post(_resolve_url(towels.id), json={}, headers=SAME_ORIGIN)
    assert foreign.json() == {"ok": False}
    assert MARK in (await client.get(HOME)).text

    resolved = await client.post(_resolve_url(towels.id), json={}, headers=SAME_ORIGIN)
    assert resolved.json() == {"ok": True}
    assert MARK not in (await client.get(HOME)).text
    again = await client.post(_resolve_url(towels.id), json={}, headers=SAME_ORIGIN)
    assert again.json() == {"ok": False}


async def test_manager_sees_every_service(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    await store_hotel_config(portal_hotel.tenant_id)
    pipe = await _closed(
        portal_hotel.tenant_id,
        "PIPE-1",
        requests_api.RequestStatus.CANCELLED,
        category_key="maintenance",
        category_name="Техника",
    )
    await _undelivered(portal_hotel.tenant_id, pipe, GuestNoticeKind.REQUEST_CANCELLED)
    await submit_login(client, portal_hotel.login)
    assert f"заявка #{pipe.daily_number} «PIPE-1» отменена." in (await client.get(HOME)).text


async def test_reopened_request_hides_done_plaque(
    client: AsyncClient, portal_hotel: PortalHotel
) -> None:
    """«Выполнена» звонком гостю после «Вернуть в работу» — неправда: плашка прячется."""
    await store_hotel_config(portal_hotel.tenant_id)
    towels = await _closed(portal_hotel.tenant_id, "TOWELS-305")
    await _undelivered(portal_hotel.tenant_id, towels)
    await submit_login(client, portal_hotel.login)
    assert MARK in (await client.get(HOME)).text
    with tenant_context(portal_hotel.tenant_id):
        await requests_api.reopen_request(towels.id)
    assert MARK not in (await client.get(HOME)).text


async def test_resolve_keeps_csrf_contract(client: AsyncClient, portal_hotel: PortalHotel) -> None:
    towels = await _closed(portal_hotel.tenant_id, "TOWELS-305")
    await _undelivered(portal_hotel.tenant_id, towels)
    await submit_login(client, portal_hotel.login)
    without_origin = await client.post(_resolve_url(towels.id), json={})
    assert without_origin.status_code == 403
    with tenant_context(portal_hotel.tenant_id):
        assert [n.request_id for n in await undelivered.list_unresolved()] == [towels.id]


async def test_latest_notice_of_a_request_wins_and_reason_reads_as_sentence(
    portal_hotel: PortalHotel,
) -> None:
    request = await _make_request(portal_hotel.tenant_id, "Ужин", room_number=None)
    await _undelivered(portal_hotel.tenant_id, request)
    await _undelivered(
        portal_hotel.tenant_id,
        request,
        GuestNoticeKind.REQUEST_REOPENED,
        UndeliveredReason.CHANNEL_UNAVAILABLE,
    )
    with tenant_context(portal_hotel.tenant_id):
        (notice,) = await undelivered.list_unresolved()
    assert notice.kind is GuestNoticeKind.REQUEST_REOPENED
    text = guest_undelivered_api.notice_text(notice, request)
    assert text.startswith(f"Гостю (комната не указана) {MARK}: заявка")
    assert "«Ужин» снова в работе. Канал сейчас не может его отправить. Сообщите" in text


def test_every_notice_kind_and_reason_has_words() -> None:
    assert set(guest_undelivered_api.STATE_TEXTS) == set(GuestNoticeKind)
    assert set(undelivered.REASON_TEXTS) == set(UndeliveredReason)
