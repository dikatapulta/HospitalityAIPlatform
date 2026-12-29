"""Лента календаря «Продаж» по личной ссылке и кнопки к ней (spec 0100 §9, #1526).

`GET /staff/{slug}/sales/calendar/{token}.ics` — дверь без сессии: её читают программы
календаря (Outlook, Google, телефон), cookie кабинета у них нет. Проверки — от дешёвой к дорогой:

1. флаг контура `ENABLE_SALES_CALENDAR` — иначе 404, маршрута как бы нет;
2. отель по slug — неизвестный 404;
3. частота: не больше `FEED_READS_PER_HOUR` чтений одной ссылки (ключ — отель и начало хэша
   токена, сам токен в Redis не попадает) — иначе 429 ERR-SALES-070 с `Retry-After`;
4. раздел открыт в наборе разделов отеля, ссылка жива, у хозяина действующее членство
   и отметка раздела — иначе 404: неизвестная, отозванная, заменённая ссылка и ссылка ушедшего
   неразличимы.

Ответ — `text/calendar`, `Cache-Control: no-store`: прокси и Cloudflare не держат копию
отозванной ленты. Токен в логе доступа и Sentry — `***` (`shared/logging._SECRET_PATH_PATTERNS`),
сам маршрут его не пишет. Что в ленте — `modules/sales/calendar_feed.py`.

Кнопки вкладки «Мои дела» — канон действий `sales_api.py`: `POST …/api/sales/calendar` —
новая ссылка (адрес — в ответе, один раз), `POST …/api/sales/calendar/revoke` — «Отозвать
ссылку». Тексты — запись founder-review PR этой задачи.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import find_hotel
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.humanize import month_day_ru
from hospitality.shared.logging import get_logger
from hospitality.shared.ratelimit import consume_rate_limit
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import sales
from hospitality.staff_portal.sales_views import hotel_today
from hospitality.staff_portal.sections import require_section_open

logger = get_logger(module=__name__)

router = APIRouter(tags=["staff-portal"])

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_SALES_CALENDAR_RATE_LIMITED: Final = "ERR-SALES-070"
# Чтений одной ссылки в час: календарь телефона просит ленту раз в 5–15 минут, Outlook и
# Google — раз в несколько часов; одна ссылка на трёх устройствах — до 40 в час.
FEED_READS_PER_HOUR: Final = 60
_WINDOW_SECONDS: Final = 3600
_RATE_SCOPE: Final = "sales_calendar_feed"
_RATE_KEY_CHARS: Final = 16

TITLE: Final = "Календарь"
HINT: Final = (
    "Сроки ваших запросов — в календаре телефона, Outlook или Google. В календаре только вид "
    "срока и номер запроса, без имён, клиентов и сумм."
)
ISSUED: Final = (
    "Ссылка выдана {day}. Календарь сам перечитывает её — обычно раз в час или несколько часов."
)
SUBSCRIBE: Final = "Подписаться на календарь"
RENEW: Final = "Новая ссылка"
RENEW_CONFIRM: Final = "Прежняя ссылка перестанет работать. Выдать новую?"
REVOKE: Final = "Отозвать ссылку"
REVOKE_CONFIRM: Final = "Календарь перестанет получать сроки. Отозвать ссылку?"
LINK_HINT: Final = (
    "Ссылка — только для вас, и показываем её один раз. Скопируйте её в календарь: в Outlook — "
    "«Добавить календарь» → «Из Интернета», в Google — «Другие календари» → «Добавить по URL», "
    "на телефоне — «Открыть в календаре»."
)
OPEN: Final = "Открыть в календаре"


class CalendarLink(BaseModel):
    """Ответ «Подписаться на календарь»: адрес ленты — его больше нигде не увидеть."""

    url: str


def calendar_on() -> bool:
    """Флаг контура (`ENABLE_SALES_CALENDAR`): выключен — ни кнопки, ни ленты."""
    return get_settings().enable_sales_calendar


def feed_url(tenant_slug: str, token: str) -> str:
    """Абсолютный адрес ленты (канон `checkin.bind_link_url`): его вписывают в чужую программу."""
    base = get_settings().public_base_url.rstrip("/")
    return f"{base}/staff/{tenant_slug}/sales/calendar/{token}.ics"


async def calendar_context(actor: sales_api.SalesActor, config: TenantConfig) -> dict[str, Any]:
    """Блок «Календарь» вкладки «Мои дела»; флаг выключен — блока нет."""
    if not calendar_on():
        return {"calendar": None}
    issued = await sales_api.calendar_issued_at(actor)
    day = None
    if issued is not None:
        local = issued.astimezone(config.tzinfo).date()
        day = "сегодня" if local == hotel_today(config) else month_day_ru(local)
    return {
        "calendar": {
            "title": TITLE,
            "hint": HINT,
            "issued": ISSUED.format(day=day) if day is not None else None,
            "subscribe": SUBSCRIBE,
            "renew": RENEW,
            "renew_confirm": RENEW_CONFIRM,
            "revoke": REVOKE,
            "revoke_confirm": REVOKE_CONFIRM,
            "link_hint": LINK_HINT,
            "open": OPEN,
        }
    }


def _require_on() -> None:
    if not calendar_on():
        raise HTTPException(status_code=404)


@router.get(
    "/{tenant_slug}/sales/calendar/{token}.ics",
    response_class=Response,
    summary="«Продажи»: лента календаря сотрудника по личной ссылке (spec 0100 §9)",
)
async def sales_calendar_feed(request: Request, tenant_slug: str, token: str) -> Response:
    _require_on()
    hotel = await find_hotel(tenant_slug)
    if hotel is None:
        raise HTTPException(status_code=404)
    with tenant_context(hotel.tenant_id):
        await _within_rate_limit(hotel.tenant_id, token)
        await require_section_open(request)
        text = await sales_api.calendar_feed(token)
    if text is None:
        logger.info("sales.calendar_unknown_link")
        raise HTTPException(status_code=404)
    return Response(
        text,
        media_type="text/calendar; charset=utf-8",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


async def _within_rate_limit(tenant_id: uuid.UUID, token: str) -> None:
    # Ключ начинается с tenant_id (P-4: у Redis нет RLS); вместо токена — начало его хэша.
    key = f"{tenant_id}:{sales_api.hash_calendar_token(token)[:_RATE_KEY_CHARS]}"
    decision = await consume_rate_limit(
        _RATE_SCOPE, key, limit=FEED_READS_PER_HOUR, window_seconds=_WINDOW_SECONDS
    )
    if decision.allowed:
        return
    if decision.first_rejection:
        logger.warning(
            "sales.calendar_rate_limited",
            error_code=ERR_SALES_CALENDAR_RATE_LIMITED,
            limit=FEED_READS_PER_HOUR,
        )
    raise AppError(
        code=ERR_SALES_CALENDAR_RATE_LIMITED,
        message=f"More than {FEED_READS_PER_HOUR} calendar reads in an hour; try again later",
        status_code=429,
        headers={"Retry-After": str(_WINDOW_SECONDS)},
    )


@router.post(
    "/{tenant_slug}/api/sales/calendar",
    summary="«Продажи»: подписаться на календарь — новая личная ссылка (spec 0100 §9)",
)
async def subscribe_sales_calendar(request: Request) -> CalendarLink:
    _require_on()
    staff, _, actor = await sales.action(request)
    token = await sales_api.subscribe_calendar(actor)
    return CalendarLink(url=feed_url(staff.tenant_slug, token))


@router.post(
    "/{tenant_slug}/api/sales/calendar/revoke",
    summary="«Продажи»: отозвать ссылку на календарь (spec 0100 §9)",
)
async def revoke_sales_calendar(request: Request) -> dict[str, bool]:
    _require_on()
    _, _, actor = await sales.action(request)
    await sales_api.revoke_calendar(actor)
    return {"ok": True}
