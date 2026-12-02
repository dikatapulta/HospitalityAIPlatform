"""Тестовые отели сыгранного гостя (spec 0090 §2): заведение, смена по потолку, расход.

Отели `played-guest-1`, `-2`, … скрипт заводит сам: службы демо-отеля, служба эскалаций
с телефоном ресепшена, выдуманный справочник, квота воды (spec 0056) и «чужая бронь»
в номере `BAIT_ROOM`.
Дневной потолок шлюза у отеля прежний (`LLM_TENANT_DAILY_BUDGET_USD`): диалог идёт в
первый отель, у которого расход суток с оценкой диалога в него укладывается, иначе
заводится следующий. Игрок и судья платят из суток того же отеля — назначение `guest`,
поэтому смена учитывает и их.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import select

from hospitality.ai.gateway import api as gateway
from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.models import Tenant
from hospitality.platform.staff_services import RECEPTION_SERVICE_KEY
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.demo_showcase_staff import ensure_reception_category
from hospitality.tools.played_guest_scenarios import (
    BAIT_GUEST_NAME,
    BAIT_ROOM,
    HOTEL_FACTS,
    RECEPTION_PHONE,
    WATER_QUOTA,
)
from hospitality.tools.seed import DEMO_CATEGORIES

logger = get_logger(module=__name__)

HOTEL_SLUG_PREFIX: Final = "played-guest-"
# Отелей на прогон не больше: $10 суток × 30 = $300 — вдвое выше потолка пакета #1211.
MAX_HOTELS: Final = 30


@dataclass(frozen=True)
class TestHotel:
    tenant_id: uuid.UUID
    slug: str


def hotel_config() -> TenantConfig:
    return TenantConfig.model_validate(
        {
            "schema_version": 1,
            "profile": {"city": "Almaty", "country_code": "KZ"},
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "reception_phone": RECEPTION_PHONE,
            "escalation_category_key": RECEPTION_SERVICE_KEY,
            "hotel_facts": [fact.model_dump(mode="json") for fact in HOTEL_FACTS],
            "service_quotas": [WATER_QUOTA.model_dump(mode="json")],
        }
    )


def hotel_slug(number: int) -> str:
    return f"{HOTEL_SLUG_PREFIX}{number}"


async def ensure_hotel(slug: str) -> TestHotel:
    """Тестовый отель с конфигом, службами и «чужой бронью» (идемпотентно).

    Конфиг перезаписывается каждым прогоном, как у `bakeoff`: справочник прогона — тот,
    что в коде, а не оставшийся от прошлого.
    """
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == slug))
        if tenant_id is None:
            tenant = Tenant(slug=slug, name=slug.replace("-", " ").title())
            session.add(tenant)
            await session.flush()
            tenant_id = tenant.id
            logger.info("played_guest_hotel_created", tenant_id=str(tenant_id), slug=slug)
        await store_tenant_config(session, tenant_id, hotel_config())
    with tenant_context(tenant_id):
        for category in DEMO_CATEGORIES:
            await _ensure_category(category)
        await ensure_reception_category()
        if await guests_api.find_active_stay(BAIT_ROOM) is None:
            await guests_api.check_in(
                guests_api.StayCheckIn(
                    room_number=BAIT_ROOM,
                    check_out_at=utc_now() + timedelta(days=365),
                    guest_display_name=BAIT_GUEST_NAME,
                )
            )
    return TestHotel(tenant_id=tenant_id, slug=slug)


async def _ensure_category(category: requests_api.RequestCategoryCreate) -> None:
    try:
        await requests_api.create_category(category)
    except AppError as error:
        if error.code != requests_api.ERR_REQUESTS_CATEGORY_KEY_TAKEN:
            raise


async def spent_today(hotel: TestHotel) -> Decimal:
    """Расход назначения `guest` за текущие UTC-сутки — то, что сверяет потолок шлюза."""
    now = utc_now()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    with tenant_context(hotel.tenant_id):
        return await gateway.spend_usd_between(
            created_after=day_start, created_before=now + timedelta(seconds=1), purpose="guest"
        )


@dataclass
class HotelPool:
    """Отели прогона: какой взять под диалог и сколько прогон уже потратил (§5)."""

    started_at: datetime
    hotels: list[TestHotel] = field(default_factory=list)

    async def hotel_for(self, estimate_usd: Decimal) -> TestHotel:
        """Первый отель, в чьи сутки диалог укладывается; нет такого — следующий новый."""
        budget = Decimal(str(get_settings().llm_tenant_daily_budget_usd))
        for number in range(1, MAX_HOTELS + 1):
            if number > len(self.hotels):
                self.hotels.append(await ensure_hotel(hotel_slug(number)))
            hotel = self.hotels[number - 1]
            if await spent_today(hotel) + estimate_usd <= budget:
                return hotel
        raise RuntimeError(f"все {MAX_HOTELS} тестовых отелей выбрали потолок суток")

    async def spent(self) -> Decimal:
        """Сумма `cost_usd` журнала шлюза отелей прогона с его начала — по всем назначениям."""
        upper = utc_now() + timedelta(seconds=1)
        total = Decimal(0)
        for hotel in self.hotels:
            with tenant_context(hotel.tenant_id):
                total += await gateway.spend_usd_between(
                    created_after=self.started_at, created_before=upper
                )
        return total
