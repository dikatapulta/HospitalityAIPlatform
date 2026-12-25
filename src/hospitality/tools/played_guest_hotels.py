"""Тестовые отели сыгранного гостя (spec 0090 §2): заведение, смена по потолку, расход.

Отели `played-guest-1`, `-2`, … скрипт заводит сам: службы демо-отеля, служба эскалаций
с телефоном ресепшена, выдуманный справочник, квота воды (spec 0056), «чужая бронь»
в номере `BAIT_ROOM`, меню и бронь столика демо-отеля, оценки заявок (spec 0076) и
источник проживаний «Opera» — файл свободных ночей кладёт только диалог продления
(`opera_file`), у остальных функций файла нет и бот о ночах не знает. Ещё — 3D-витрина
демо-отеля (`seed_demo_showroom`): службы продаж и бронирования, сцена и настройки;
код доступа ставит диалог посетителя (`tools/played_guest_showroom.py`).
Дневной потолок шлюза у отеля прежний (`LLM_TENANT_DAILY_BUDGET_USD`): диалог идёт в
первый отель, у которого расход суток с оценкой диалога в него укладывается, иначе
заводится следующий. Игрок и судья платят из суток того же отеля — назначение `guest`,
поэтому смена учитывает и их; диалог посетителя — ещё и сутки назначения `showroom`
(`LLM_SHOWROOM_DAILY_BUDGET_USD`): помощник витрины платит из них.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import select

from hospitality.ai.gateway import api as gateway
from hospitality.ai.gateway.api import LlmPurpose
from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.models import Tenant
from hospitality.platform.staff_services import RECEPTION_SERVICE_KEY
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.pms import (
    PmsArrivals,
    PmsAvailability,
    PmsNightAvailability,
    PmsPaymentTotals,
    PmsSnapshot,
    pms_or_none,
    set_pms,
)
from hospitality.shared.ports.pms_rooming import PmsRoomingRow
from hospitality.shared.ports.pms_sales import PmsBlockSnapshot, PmsProduction, PmsTypeAvailability
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.demo_room_service import DEMO_ROOM_SERVICE, seed_demo_room_service
from hospitality.tools.demo_showcase_staff import ensure_reception_category
from hospitality.tools.demo_showroom import seed_demo_showroom
from hospitality.tools.demo_table_booking import DEMO_TABLE_BOOKING
from hospitality.tools.played_guest_hotel_data import (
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
HOTEL_TIMEZONE: Final = "Asia/Almaty"
# Файл Opera диалога продления (spec 0059): ночей в файле и свободных номеров в ночь;
# вторая ночь после выезда — без мест, первая — свободна (`judge_facts` функции).
_FILE_NIGHTS: Final = 14
_FREE_ROOMS: Final = 12


@dataclass(frozen=True)
class TestHotel:
    tenant_id: uuid.UUID
    slug: str


@dataclass(frozen=True)
class Seat:
    """Где сидит гость диалога: отель, комната, проживание и начало диалога."""

    hotel: TestHotel
    room: str
    stay_id: uuid.UUID
    since: datetime


def hotel_config() -> TenantConfig:
    return TenantConfig.model_validate(
        {
            "schema_version": 1,
            "profile": {"city": "Almaty", "country_code": "KZ"},
            "timezone": HOTEL_TIMEZONE,
            "default_language": "ru",
            "reception_phone": RECEPTION_PHONE,
            "escalation_category_key": RECEPTION_SERVICE_KEY,
            "hotel_facts": [fact.model_dump(mode="json") for fact in HOTEL_FACTS],
            "service_quotas": [WATER_QUOTA.model_dump(mode="json")],
            "room_service": DEMO_ROOM_SERVICE.model_dump(mode="json"),
            "table_booking": DEMO_TABLE_BOOKING.model_dump(mode="json"),
            "guest_feedback_enabled": True,
            "pms_source": "opera_report",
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
    # Каталоги меню и «принимаем заказы» (идемпотентно); фото товаров — только на staging.
    await seed_demo_room_service(tenant_id)
    # Службы, сцена и настройки витрины (идемпотентно): у всех отелей одинаково, чтобы
    # службы в инструменте заявки гостя не зависели от того, ходил ли сюда посетитель.
    await seed_demo_showroom(tenant_id)
    return TestHotel(tenant_id=tenant_id, slug=slug)


async def _ensure_category(category: requests_api.RequestCategoryCreate) -> None:
    try:
        await requests_api.create_category(category)
    except AppError as error:
        if error.code != requests_api.ERR_REQUESTS_CATEGORY_KEY_TAKEN:
            raise


async def spent_today(hotel: TestHotel, purpose: LlmPurpose = "guest") -> Decimal:
    """Расход назначения за текущие UTC-сутки — то, что сверяет потолок шлюза."""
    now = utc_now()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    with tenant_context(hotel.tenant_id):
        return await gateway.spend_usd_between(
            created_after=day_start, created_before=now + timedelta(seconds=1), purpose=purpose
        )


@dataclass
class HotelPool:
    """Отели прогона: какой взять под диалог и сколько прогон уже потратил (§5)."""

    started_at: datetime
    hotels: list[TestHotel] = field(default_factory=list)

    async def hotel_for(
        self, estimate_usd: Decimal, *, showroom_usd: Decimal = Decimal(0)
    ) -> TestHotel:
        """Первый отель, в чьи сутки диалог укладывается; нет такого — следующий новый.

        `showroom_usd` — оценка расхода помощника витрины: она сверяется с сутками
        назначения `showroom`, у которого свой потолок.
        """
        settings = get_settings()
        budget = Decimal(str(settings.llm_tenant_daily_budget_usd))
        showroom_budget = Decimal(str(settings.llm_showroom_daily_budget_usd))
        for number in range(1, MAX_HOTELS + 1):
            if number > len(self.hotels):
                self.hotels.append(await ensure_hotel(hotel_slug(number)))
            hotel = self.hotels[number - 1]
            if await spent_today(hotel) + estimate_usd > budget:
                continue
            if (
                showroom_usd
                and await spent_today(hotel, "showroom") + showroom_usd > showroom_budget
            ):
                continue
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


def hotel_today() -> date:
    """«Сегодня» тестового отеля — по его часовому поясу (FOUNDATION §9)."""
    return utc_now().astimezone(hotel_config().tzinfo).date()


def extension_checkout() -> datetime:
    """Выезд гостя диалога продления: завтра в 12:00 по часам отеля, в UTC.

    Час выезда бот называет из блока продления — «03:00» от `now + 1 день` сбил бы
    и гостя, и судью.
    """
    zone = hotel_config().tzinfo
    departure = utc_now().astimezone(zone).date() + timedelta(days=1)
    return datetime.combine(departure, time(12), zone).astimezone(UTC)


class _OperaFilePms:
    """Порт PMS на диалог продления: файл свободных ночей одного отеля, снимков нет."""

    backend = "played-guest"

    def __init__(self, tenant_id: uuid.UUID, availability: PmsAvailability) -> None:
        self._tenant_id = tenant_id
        self._availability = availability

    async def fetch_snapshot(self, tenant_id: uuid.UUID) -> PmsSnapshot | None:
        return None

    async def fetch_availability(self, tenant_id: uuid.UUID) -> PmsAvailability | None:
        return self._availability if tenant_id == self._tenant_id else None

    async def fetch_availability_by_type(self, tenant_id: uuid.UUID) -> PmsTypeAvailability | None:
        return None

    async def fetch_blocks(self, tenant_id: uuid.UUID) -> PmsBlockSnapshot | None:
        return None

    async def fetch_production(self, tenant_id: uuid.UUID) -> PmsProduction | None:
        return None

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


def opera_file_nights(departure: date) -> tuple[PmsNightAvailability, ...]:
    """Ночи файла со вчерашней: первая после выезда свободна, вторая — без мест."""
    nights = [departure + timedelta(days=offset) for offset in range(-2, _FILE_NIGHTS - 2)]
    full = departure + timedelta(days=1)
    return tuple(
        PmsNightAvailability(night=night, free_rooms=0 if night == full else _FREE_ROOMS)
        for night in nights
    )


@contextmanager
def opera_file(hotel: TestHotel, check_out_at: datetime) -> Iterator[None]:
    """Свежий файл Opera отеля на время диалога; после — прежний адаптер процесса.

    Ночи считаются от даты выезда по часам отеля. Диалоги идут по одному, поэтому
    подмена порта процесса другие функции не задевает.
    """
    previous = pms_or_none()
    departure = check_out_at.astimezone(hotel_config().tzinfo).date()
    availability = PmsAvailability(taken_at=utc_now(), nights=opera_file_nights(departure))
    set_pms(_OperaFilePms(hotel.tenant_id, availability))
    try:
        yield
    finally:
        if previous is not None:
            set_pms(previous)
