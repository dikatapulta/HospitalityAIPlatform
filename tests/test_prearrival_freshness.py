"""Свежесть отчёта заездов (spec 0101 §7, #1551): алерт, возраст в метрике, полоса кабинета.

Отчёт кладёт Fake-адаптер с заданным `taken_at`, сверку зовёт тот же шаг, что воркер.
Полоса — на странице заселения, как полосы выгрузки «в доме» (`test_pms_cabinet.py`).
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from prometheus_client import REGISTRY

from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.prearrival_config import PrearrivalConfig
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.ports.pms import PmsArrivalRow, pms_or_none, set_pms
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import opera
from hospitality.staff_portal.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    HOTEL_SLUG,
    PortalHotel,
    _fake_rate_limit,
    client,
    portal_hotel,
    submit_login,
)
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    canonical_database,
    migrated_database_name,
)
from tests.prearrival_hotel import ZONE, add_hotel, today

CHECKIN_PAGE = f"/staff/{HOTEL_SLUG}/checkin"
# Интервал отчёта по умолчанию — 60 минут: «устарел» — старше трёх часов.
STALE = timedelta(hours=3, minutes=5)


@pytest.fixture
def pms() -> Iterator[FakePmsAdapter]:
    """Fake-адаптер в порту; у теста страницы — после `client`: `create_app` кладёт свой."""
    previous = pms_or_none()
    adapter = FakePmsAdapter()
    set_pms(adapter)
    try:
        yield adapter
    finally:
        if previous is not None:
            set_pms(previous)


def send(pms: FakePmsAdapter, hotel: uuid.UUID, *, age: timedelta) -> None:
    row = PmsArrivalRow(booking_ref="A1", arrival=today())
    pms.set_arrivals(hotel, [row], taken_at=utc_now() - age)


async def test_stale_report_alerts_once_and_fresh_again(
    pms: FakePmsAdapter, canonical_database: None
) -> None:
    hotel = await add_hotel("hotel-fresh", links=False)  # алерт — и на этапе замера (§7)
    alerts: list[str] = []

    async def collect(text: str) -> None:
        alerts.append(text)

    send(pms, hotel, age=STALE)
    await prearrival_api.sync_arrivals_from_pms(alert_sender=collect)
    await prearrival_api.sync_arrivals_from_pms(alert_sender=collect)  # тот же эпизод — тихо

    assert len(alerts) == 1
    assert alerts[0].startswith("🔴") and prearrival_api.ERR_PREARRIVAL_REPORT_STALE in alerts[0]
    age = REGISTRY.get_sample_value("pms_arrivals_snapshot_age_seconds", {"tenant_id": str(hotel)})
    assert age is not None and age >= STALE.total_seconds()

    send(pms, hotel, age=timedelta(minutes=1))
    await prearrival_api.sync_arrivals_from_pms(alert_sender=collect)

    assert len(alerts) == 2 and alerts[1].startswith("✅")


async def test_no_report_yet_no_alert_and_no_age(
    pms: FakePmsAdapter, canonical_database: None
) -> None:
    hotel = await add_hotel("hotel-silent")
    alerts: list[str] = []

    async def collect(text: str) -> None:
        alerts.append(text)

    await prearrival_api.sync_arrivals_from_pms(alert_sender=collect)

    assert alerts == []
    age = REGISTRY.get_sample_value("pms_arrivals_snapshot_age_seconds", {"tenant_id": str(hotel)})
    assert age is None
    with tenant_context(hotel):
        assert await prearrival_api.arrivals_report_stale_since() is None


async def test_strip_only_while_stale_and_with_links(
    pms: FakePmsAdapter, canonical_database: None
) -> None:
    hotel = await add_hotel("hotel-links")
    quiet = await add_hotel("hotel-no-links", links=False)
    for tenant in (hotel, quiet):
        send(pms, tenant, age=STALE)
    await prearrival_api.sync_arrivals_from_pms()

    with tenant_context(hotel):
        since = await prearrival_api.arrivals_report_stale_since()
    with tenant_context(quiet):
        assert await prearrival_api.arrivals_report_stale_since() is None
    report = await pms.fetch_arrivals(hotel)
    assert report is not None and since == report.taken_at

    send(pms, hotel, age=timedelta(minutes=1))
    await prearrival_api.sync_arrivals_from_pms()
    with tenant_context(hotel):
        assert await prearrival_api.arrivals_report_stale_since() is None


def test_strip_text_names_the_time_and_the_way_out() -> None:
    now = datetime(2026, 12, 24, 18, 0, tzinfo=ZONE)
    today_at = datetime(2026, 12, 24, 14, 5, tzinfo=ZONE).astimezone(UTC)
    yesterday_at = datetime(2026, 12, 23, 22, 40, tzinfo=ZONE).astimezone(UTC)

    assert opera.arrivals_strip_text(None, ZONE, now) is None
    assert opera.arrivals_strip_text(today_at, ZONE, now) == (
        "Заезды из Opera не обновлялись с 14:05 — печатайте листок из карточки."
    )
    assert "не обновлялись с 23.12 22:40 —" in str(
        opera.arrivals_strip_text(yesterday_at, ZONE, now)
    )


async def test_checkin_page_shows_the_strip(
    client: AsyncClient, portal_hotel: PortalHotel, pms: FakePmsAdapter
) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            portal_hotel.tenant_id,
            TenantConfig.model_validate(
                {
                    "profile": HotelProfile(city="Almaty", country_code="KZ"),
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "pms_source": "opera_report",
                    "prearrival": PrearrivalConfig(links_enabled=True),
                }
            ),
        )
    await submit_login(client, portal_hotel.login)
    page = (await client.get(CHECKIN_PAGE)).text
    assert "Заезды из Opera не обновлялись" not in page

    send(pms, portal_hotel.tenant_id, age=STALE)
    await prearrival_api.sync_arrivals_from_pms()
    page = (await client.get(CHECKIN_PAGE)).text

    assert "Заезды из Opera не обновлялись с " in page
    assert "печатайте листок из карточки." in page
