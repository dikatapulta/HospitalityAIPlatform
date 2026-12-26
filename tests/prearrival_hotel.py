"""Отель для тестов самозаселения (spec 0101): Fake PMS в порту, сверки — тем же путём, что воркер.

Тесты — на верхнем уровне: Fake живёт в `integrations/`, а тесты модуля импортировать
адаптеры не вправе (контракт 2 import-linter), — канон `tests/test_pms_sync.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from datetime import date, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.models import ArrivalInvite, ArrivalLink
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import Tenant
from hospitality.platform.prearrival_config import PrearrivalConfig
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.ports.pms import PmsArrivalRow, pms_or_none, set_pms
from hospitality.shared.tenancy import tenant_context

ZONE = ZoneInfo("Asia/Almaty")


def today() -> date:
    return utc_now().astimezone(ZONE).date()


@pytest.fixture
def pms() -> Iterator[FakePmsAdapter]:
    """Fake-адаптер в порту на время теста; прежний — обратно (канон `fake_file_storage`)."""
    previous = pms_or_none()
    adapter = FakePmsAdapter()
    set_pms(adapter)
    try:
        yield adapter
    finally:
        if previous is not None:
            set_pms(previous)


# Что включить, чтобы у отеля была анкета до заезда (spec 0104): она стоит на письмах в `auto`,
# а те — на ящике ресепшена.
FORM_STAGE: Final[Mapping[str, Any]] = {
    "messages": "auto",
    "mailbox": "reception@hotel.example",
    "form_enabled": True,
}


async def add_hotel(
    slug: str,
    *,
    links: bool = True,
    pms_source: str = "opera_report",
    room_attempts: int = 5,
    prearrival: Mapping[str, Any] | None = None,
) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.flush()
        await store_tenant_config(
            session,
            tenant.id,
            TenantConfig.model_validate(
                {
                    "profile": HotelProfile(city="Almaty", country_code="KZ"),
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "pms_source": pms_source,
                    "prearrival": PrearrivalConfig.model_validate(
                        {
                            "links_enabled": links,
                            "room_attempts": room_attempts,
                            **(prearrival or {}),
                        }
                    ),
                }
            ),
        )
        return tenant.id


@pytest.fixture
async def hotel(canonical_database: None) -> uuid.UUID:
    """Отель с Opera и включёнными ссылками заезда."""
    return await add_hotel("hotel-prearrival")


async def report(pms: FakePmsAdapter, hotel: uuid.UUID, *rows: tuple[str, date]) -> None:
    """Отель шлёт отчёт заездов, воркер сверяет — то, что делают отель и воркер."""
    pms.set_arrivals(hotel, [PmsArrivalRow(booking_ref=ref, arrival=day) for ref, day in rows])
    await prearrival_api.sync_arrivals_from_pms()


async def check_in_booking(pms: FakePmsAdapter, hotel: uuid.UUID, room: str, ref: str) -> None:
    """Бронь заселена в Opera, снимок «в доме» пришёл, сверка проживаний завела Stay."""
    pms.check_in_room(hotel, room, ref, arrival=today(), departure=today() + timedelta(days=2))
    pms.publish(hotel)
    await guests_api.sync_stays_from_pms()


async def check_out_booking(pms: FakePmsAdapter, hotel: uuid.UUID, ref: str) -> None:
    pms.check_out_booking(hotel, ref)
    for _ in range(2):  # выезд — со второго снимка без брони (spec 0058 §2.2)
        pms.publish(hotel)
        await guests_api.sync_stays_from_pms()


async def invites(hotel: uuid.UUID) -> dict[str, ArrivalInvite]:
    with tenant_context(hotel):
        async with session_scope() as session:
            return {i.booking_ref: i for i in await session.scalars(select(ArrivalInvite))}


async def invite_links(hotel: uuid.UUID, invite_id: uuid.UUID) -> list[ArrivalLink]:
    with tenant_context(hotel):
        async with session_scope() as session:
            return list(
                await session.scalars(
                    select(ArrivalLink)
                    .where(ArrivalLink.invite_id == invite_id)
                    .order_by(ArrivalLink.created_at)
                )
            )


async def issue(
    hotel: uuid.UUID,
    booking_ref: str,
    via: prearrival_api.LinkDelivery = prearrival_api.LinkDelivery.EMAIL,
) -> str:
    invite = (await invites(hotel))[booking_ref]
    with tenant_context(hotel):
        return await prearrival_api.issue_arrival_link(invite.id, delivered_via=via)
