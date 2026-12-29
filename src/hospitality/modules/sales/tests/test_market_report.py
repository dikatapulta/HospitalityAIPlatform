"""Отчёт о рынке (spec 0100 §8, #1525): загружает руководитель отдела номеров, хранятся числа,
неразобранный файл ничего не пишет, блок обзора — снимок месяца, выключатель и изоляция отелей."""

# ruff: noqa: F811

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.market_models import SalesMarketReport
from hospitality.modules.sales.tests.conftest import Hotel, make_hotel
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import market_report  # noqa: F401  (фикстура для pytest)

ROOMS = sales_api.SalesDepartment.ROOMS
HEADER = (
    "period_start,period_end,currency,hotel_occupancy,hotel_adr,hotel_revpar,"
    "market_occupancy,market_adr,market_revpar"
)


def report(start: str, end: str, hotel_adr: str = "45000") -> bytes:
    return f"{HEADER}\n{start},{end},KZT,72.5,{hotel_adr},32625,68,42000,28560\n".encode()


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


async def count(hotel: Hotel) -> int:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return await session.scalar(select(func.count()).select_from(SalesMarketReport)) or 0


@pytest.mark.usefixtures("market_report")
async def test_head_uploads_and_overview_shows_month(hotel: Hotel) -> None:
    november = date(2026, 11, 1)
    with tenant_context(hotel.tenant_id):
        assert await sales_api.month_market_report(hotel.rooms_head, ROOMS, november) is None
        read = await sales_api.upload_market_report(
            hotel.rooms_head, report("2026-11-01", "2026-11-30")
        )
        assert read.backend == "fake" and read.revpar_index == Decimal("114.2")
        # Повтор за тот же период — в силе последний.
        await sales_api.upload_market_report(
            hotel.rooms_head, report("2026-11-01", "2026-11-30", hotel_adr="46000")
        )
        # Неделя внутри месяца кончается раньше — месячный остаётся в блоке.
        await sales_api.upload_market_report(hotel.rooms_head, report("2026-11-16", "2026-11-22"))
        shown = await sales_api.month_market_report(hotel.rooms_head, ROOMS, november)
        assert shown is not None and shown.hotel_adr == Decimal("46000.00")
        assert (
            await sales_api.month_market_report(hotel.rooms_head, ROOMS, date(2026, 12, 1)) is None
        )
        events = sales_api.SalesDepartment.EVENTS
        assert await sales_api.month_market_report(hotel.rooms_head, events, november) is None
        assert await count(hotel) == 3

    other = await make_hotel("hotel-sales-other")
    with tenant_context(other.tenant_id):
        assert await sales_api.month_market_report(other.rooms_head, ROOMS, november) is None


@pytest.mark.usefixtures("market_report")
async def test_rights_and_unreadable_file(hotel: Hotel) -> None:
    data = report("2026-11-01", "2026-11-30")
    with tenant_context(hotel.tenant_id):
        assert await code(sales_api.upload_market_report(hotel.rooms, data)) == "ERR-SALES-006"
        assert await code(sales_api.upload_market_report(hotel.events, data)) == "ERR-SALES-001"
        assert await code(sales_api.upload_market_report(hotel.nobody, data)) == "ERR-SALES-001"
        assert not sales_api.can_upload_market_report(hotel.rooms)
        assert sales_api.can_upload_market_report(hotel.rooms_head)
        with pytest.raises(AppError) as caught:
            await sales_api.upload_market_report(hotel.rooms_head, b"%PDF-1.7 not a csv")
        assert caught.value.code == sales_api.ERR_SALES_MARKET_REPORT_UNREADABLE
        assert caught.value.status_code == 422 and caught.value.details
        assert await count(hotel) == 0


async def test_switch_off_hides_block_and_upload(hotel: Hotel, market_report: None) -> None:
    with tenant_context(hotel.tenant_id):
        await sales_api.upload_market_report(hotel.rooms_head, report("2026-11-01", "2026-11-30"))
    patcher = pytest.MonkeyPatch()
    patcher.setenv("ENABLE_SALES_MARKET_REPORT", "false")
    get_settings.cache_clear()
    try:
        with tenant_context(hotel.tenant_id):
            data = report("2026-11-01", "2026-11-30")
            assert await code(sales_api.upload_market_report(hotel.rooms_head, data)) == (
                "ERR-SALES-001"
            )
            month = date(2026, 11, 1)
            assert await sales_api.month_market_report(hotel.rooms_head, ROOMS, month) is None
            assert not sales_api.can_upload_market_report(hotel.rooms_head)
    finally:
        patcher.undo()
        get_settings.cache_clear()
