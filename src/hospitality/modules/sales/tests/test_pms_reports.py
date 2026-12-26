"""Свежесть отчётов Opera для «Продаж»: алерт молчания и метрика возраста (spec 0100 §2).

Порт PMS — заглушка в тесте: модулю адаптеры не видны (контракт 2 import-linter), а сторож
смотрит только `taken_at` отчётов. Заглушку берут и тесты сверки (`test_pms_block.py`,
`test_pms_production.py`).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.pms_report_models import SalesPmsReportState
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.config_schema import PmsSource
from hospitality.platform.models import Tenant
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.metrics import sales_pms_report_age_seconds
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.pms import (
    PmsArrivals,
    PmsAvailability,
    PmsPaymentTotals,
    PmsSnapshot,
    pms_or_none,
    set_pms,
)
from hospitality.shared.ports.pms_rooming import PmsRoomingRow
from hospitality.shared.ports.pms_sales import (
    PmsBlockSnapshot,
    PmsProduction,
    PmsRoomTypeNight,
    PmsTypeAvailability,
)
from hospitality.shared.tenancy import tenant_context


class _Reports:
    """Порт PMS с отчётами «Продаж» на отель; остальных файлов нет."""

    backend = "test"

    def __init__(self) -> None:
        self.types: dict[uuid.UUID, PmsTypeAvailability] = {}
        self.blocks: dict[uuid.UUID, PmsBlockSnapshot] = {}
        self.production: dict[uuid.UUID, PmsProduction] = {}

    def arrive(self, tenant_id: uuid.UUID, *, types_age: timedelta, blocks_age: timedelta) -> None:
        now = utc_now()
        night = PmsRoomTypeNight(night=date(2027, 4, 10), room_type="STD", free_rooms=3)
        self.types[tenant_id] = PmsTypeAvailability(taken_at=now - types_age, rows=(night,))
        self.blocks[tenant_id] = PmsBlockSnapshot(
            source_id=uuid.uuid4(), taken_at=now - blocks_age, blocks=()
        )

    async def fetch_snapshot(self, tenant_id: uuid.UUID) -> PmsSnapshot | None:
        return None

    async def fetch_availability(self, tenant_id: uuid.UUID) -> PmsAvailability | None:
        return None

    async def fetch_availability_by_type(self, tenant_id: uuid.UUID) -> PmsTypeAvailability | None:
        return self.types.get(tenant_id)

    async def fetch_blocks(self, tenant_id: uuid.UUID) -> PmsBlockSnapshot | None:
        return self.blocks.get(tenant_id)

    async def fetch_production(self, tenant_id: uuid.UUID) -> PmsProduction | None:
        return self.production.get(tenant_id)

    async def fetch_arrivals(self, tenant_id: uuid.UUID) -> PmsArrivals | None:
        return None

    async def fetch_arrival_contacts(self, tenant_id: uuid.UUID) -> PmsArrivals | None:
        return None

    async def fetch_payment_totals(self, tenant_id: uuid.UUID) -> PmsPaymentTotals | None:
        return None

    async def render_rooming_list(
        self, block_code: str, rows: Sequence[PmsRoomingRow]
    ) -> ExportFile:
        raise NotImplementedError

    async def check(self) -> bool:
        return True


@pytest.fixture
def reports(canonical_database: None) -> Iterator[_Reports]:
    previous = pms_or_none()
    port = _Reports()
    set_pms(port)
    try:
        yield port
    finally:
        if previous is not None:
            set_pms(previous)


async def _hotel(
    slug: str, *, sales: bool = True, pms_source: PmsSource = "opera_report"
) -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = Tenant(slug=slug, name=slug)
        session.add(tenant)
        await session.flush()
        await store_tenant_config(
            session,
            tenant.id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                pms_source=pms_source,
                sales_enabled=sales,
                sales=SalesConfig(pms_report_silence_minutes=180),
            ),
        )
        return tenant.id


async def _alerted(tenant_id: uuid.UUID) -> dict[str, datetime | None]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            rows = await session.execute(
                select(SalesPmsReportState.report, SalesPmsReportState.silence_alerted_at)
            )
    return {report: at for report, at in rows}


def _ages() -> dict[str, dict[str, float]]:
    """Gauge возраста: отель → вид отчёта → секунды."""
    ages: dict[str, dict[str, float]] = {}
    for metric in sales_pms_report_age_seconds.collect():
        for sample in metric.samples:
            ages.setdefault(sample.labels["tenant_id"], {})[sample.labels["report"]] = sample.value
    return ages


async def test_silent_report_alerts_once_per_episode(reports: _Reports) -> None:
    tenant_id = await _hotel("hotel-sales")
    alerts: list[str] = []

    async def sender(text: str) -> None:
        alerts.append(text)

    reports.arrive(tenant_id, types_age=timedelta(minutes=30), blocks_age=timedelta(hours=4))
    assert await sales_api.watch_pms_reports(alert_sender=sender) == 1
    assert await sales_api.watch_pms_reports(alert_sender=sender) == 0  # эпизод уже назван
    assert len(alerts) == 1
    assert sales_api.ERR_SALES_PMS_REPORT_SILENT in alerts[0]
    assert "блоки групп" in alerts[0]
    assert set(await _alerted(tenant_id)) == {"blocks"}

    # Свежий файл закрывает эпизод, новое молчание — новый алерт.
    reports.arrive(tenant_id, types_age=timedelta(minutes=5), blocks_age=timedelta(minutes=5))
    assert await sales_api.watch_pms_reports(alert_sender=sender) == 0
    assert (await _alerted(tenant_id))["blocks"] is None
    reports.arrive(tenant_id, types_age=timedelta(hours=5), blocks_age=timedelta(hours=5))
    assert await sales_api.watch_pms_reports(alert_sender=sender) == 2
    assert len(alerts) == 3


async def test_daily_production_has_its_own_silence(reports: _Reports) -> None:
    """Выручка приходит раз в сутки: полсуток без файла — не молчание, двое суток — алерт."""
    tenant_id = await _hotel("hotel-sales")
    alerts: list[str] = []

    async def sender(text: str) -> None:
        alerts.append(text)

    reports.production[tenant_id] = PmsProduction(taken_at=utc_now() - timedelta(hours=12), rows=())
    assert await sales_api.watch_pms_reports(alert_sender=sender) == 0
    reports.production[tenant_id] = PmsProduction(taken_at=utc_now() - timedelta(days=2), rows=())
    assert await sales_api.watch_pms_reports(alert_sender=sender) == 1
    assert "выручка по источникам" in alerts[0]
    assert set(await _alerted(tenant_id)) == {"production"}
    await sales_api.refresh_pms_report_age_metrics()
    assert set(_ages()[str(tenant_id)]) == {"production"}


async def test_report_that_never_came_is_not_silence(reports: _Reports) -> None:
    await _hotel("hotel-sales")

    assert await sales_api.watch_pms_reports() == 0


@pytest.mark.parametrize(("sales", "pms_source"), [(False, "opera_report"), (True, "manual")])
async def test_hotel_without_the_section_or_opera_is_not_watched(
    reports: _Reports, sales: bool, pms_source: PmsSource
) -> None:
    tenant_id = await _hotel("hotel-off", sales=sales, pms_source=pms_source)
    reports.arrive(tenant_id, types_age=timedelta(days=2), blocks_age=timedelta(days=2))

    assert await sales_api.watch_pms_reports() == 0
    await sales_api.refresh_pms_report_age_metrics()
    assert _ages() == {}


async def test_age_metric_per_hotel_and_report(reports: _Reports) -> None:
    tenant_id = await _hotel("hotel-sales")
    reports.arrive(tenant_id, types_age=timedelta(minutes=10), blocks_age=timedelta(hours=2))

    await sales_api.refresh_pms_report_age_metrics()

    ages = _ages()[str(tenant_id)]
    assert set(ages) == {"availability_by_type", "blocks"}
    assert 590 <= ages["availability_by_type"] <= 700
    assert 7190 <= ages["blocks"] <= 7300
