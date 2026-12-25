"""Выручка номеров по Opera за месяц (spec 0100 §2, #1522): сегменты, источники, компании, сегменты
отдела против плана, права и отдел. Порт PMS — заглушка `test_pms_reports._Reports`."""

# ruff: noqa: F811

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import Hotel, configure, hotel_today, make_hotel
from hospitality.modules.sales.tests.test_pms_reports import (  # noqa: F401  (фикстура)
    _Reports,
    reports,
)
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.ports.pms_sales import PmsProduction, PmsProductionRow
from hospitality.shared.tenancy import tenant_context

D = Decimal
ROOMS, EVENTS = sales_api.SalesDepartment.ROOMS, sales_api.SalesDepartment.EVENTS
SEGMENTS = [
    {"code": "GRP", "label": "Группы", "in_plan": True},
    {"code": "MICE", "label": "Группы", "in_plan": True},
    {"code": "COR", "label": "Корпоративные", "in_plan": True},
    {"code": "IND", "label": "Частные гости"},
]


def _this_month() -> date:
    return hotel_today().replace(day=1)


def _last_month() -> date:
    return (_this_month() - timedelta(days=1)).replace(day=1)


def _row(
    month: date, segment: str, source: str, company: str | None, nights: int, revenue: int
) -> PmsProductionRow:
    return PmsProductionRow(month, segment, source, company, nights, D(revenue))


@pytest.fixture
async def opera_hotel(reports: _Reports, fake_file_storage: object) -> Hotel:
    hotel = await make_hotel("hotel-sales")
    await configure(
        hotel.tenant_id,
        pms_source="opera_report",
        pms_segments=SEGMENTS,
        pms_sources=[{"code": "WEB", "label": "Сайт отеля"}],
    )
    last = _last_month()
    reports.production[hotel.tenant_id] = PmsProduction(
        taken_at=utc_now(),
        rows=(
            _row(last, "GRP", "TA", "Agency", 60, 1_200_000),
            _row(last, "grp", "WEB", "Company", 6, 200_000),
            _row(last, "MICE", "WEB", "Company", 4, 100_000),
            _row(last, "IND", "WEB", None, 200, 7_000_000),
            _row(last, "IND", "OTA", None, 100, 3_500_000),
            _row(_this_month(), "GRP", "TA", "Agency", 5, 100_000),
        ),
    )
    return hotel


async def _read(hotel: Hotel, month: date) -> sales_api.ProductionRead:
    with tenant_context(hotel.tenant_id):
        read = await sales_api.month_production(hotel.rooms_head, ROOMS, month)
    assert read is not None
    return read


async def test_month_by_segment_source_and_company(opera_hotel: Hotel) -> None:
    read = await _read(opera_hotel, _last_month())

    assert read.covered and read.month_over
    assert (read.room_nights, read.revenue) == (370, D(12_000_000))
    assert [(x.label, x.room_nights, x.revenue) for x in read.sources] == [
        ("Сайт отеля", 210, D(7_300_000)),
        ("OTA", 100, D(3_500_000)),
        ("TA", 60, D(1_200_000)),
    ]
    # Частные лица — одна строка без имени; остальные — по убыванию выручки.
    assert [(x.label, x.revenue) for x in read.companies] == [
        (None, D(10_500_000)),
        ("Agency", D(1_200_000)),
        ("Company", D(300_000)),
    ]
    assert read.plan_segments == ["Группы", "Корпоративные"]
    assert read.plan_revenue == D(1_500_000)  # только сегменты отдела, регистр кода не важен
    # «GRP», «grp» и «MICE» отель назвал одной подписью — одна строка.
    assert [x.label for x in read.segments] == ["Частные гости", "Группы"]


async def test_running_month_missing_month_and_unset_segments(opera_hotel: Hotel) -> None:
    running = await _read(opera_hotel, _this_month())
    assert running.covered and not running.month_over and running.revenue == D(100_000)

    missing = await _read(opera_hotel, date(2020, 1, 1))
    assert not missing.covered and missing.segments == []

    # Отдел не назвал свои сегменты — план со всем отелем не сравнивается.
    await configure(opera_hotel.tenant_id, pms_source="opera_report")
    unset = await _read(opera_hotel, _last_month())
    assert unset.plan_revenue is None and unset.plan_segments == []
    assert [x.label for x in unset.sources] == ["WEB", "OTA", "TA"]


async def test_only_finance_of_the_rooms_department(opera_hotel: Hotel, reports: _Reports) -> None:
    hotel, month = opera_hotel, _last_month()
    with tenant_context(hotel.tenant_id):
        assert await sales_api.month_production(hotel.viewer, ROOMS, month) is not None
        assert await sales_api.month_production(hotel.viewer, EVENTS, month) is None
        with pytest.raises(AppError) as member:
            await sales_api.month_production(hotel.rooms, ROOMS, month)
        with pytest.raises(AppError) as stranger:
            await sales_api.month_production(hotel.events, ROOMS, month)
        reports.production.clear()
        assert await sales_api.month_production(hotel.rooms_head, ROOMS, month) is None
    assert member.value.code == sales_api.ERR_SALES_FORBIDDEN
    assert stranger.value.code == sales_api.ERR_SALES_NOT_FOUND
