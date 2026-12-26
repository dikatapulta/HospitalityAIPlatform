"""Данные и расчёты страницы заселения (spec 0033 §6, PR E серии #48).

Собирает контекст шаблона `checkin.html`: форма «комната → ночи кнопками →
гости → Заселить» и карточка Stay (QR ссылки привязки — живёт до выезда, им же
печатается листок гостю; код крупно, индикатор «гость подключился», действия).
Маршруты — `checkin_pages.py`, JSON-действия карточки — `stay_api.py`; здесь только
чтение через `guests_api` (P-5, R-5) и чистые расчёты времени/QR.

Время: `check_out_at` = дата заезда + ночи, расчётный час отеля по его поясу →
UTC (spec 0033 §6; час — `TenantConfig.stay_checkout_hour`, spec 0058 §3, как у CLI
`tools/checkin`). Пояс и час — из конфига тенанта, тенант без конфига — UTC и
12:00 (канон `queue.hotel_midnight_utc`).

Просроченные проживания (spec 0043 §2.5): над формой — список «Не выехали в
срок» (`guests_api.list_overdue_stays`) с моментом автовыезда по запасу из
конфига тенанта; та же подпись — строкой на карточке просроченного Stay.

Выгрузка Opera (spec 0058 §2.5, только у `pms_source: opera_report`): полоса
над формой, блок «Не сходится с Opera» и строка карточки — тексты в `opera.py`; там же
полоса «Заезды из Opera не обновлялись…» (spec 0101 §7, только со ссылками заезда).

Листки по брони (spec 0101 §5, только при `prearrival.links_enabled`): блок под формой —
`arrival_slips.py`; в карточке — «Гость вошёл по листку брони».

Анкеты до заезда (spec 0104 §5, только при `prearrival.form_enabled` и только службе
ресепшена): блок там же — `prearrival_forms.py`.

«Заселены за день» (#832): справа от формы — заселения дня `?day=` по поясу
отеля и подключился ли гость; расчёты строк — `checkin_arrivals.py`.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Final
from urllib.parse import quote

import segno

from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform.config import (
    DEFAULT_STAY_CHECKOUT_HOUR,
    TENANT_NOT_CONFIGURED_ERROR_CODE,
    load_tenant_config,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import arrival_slips, checkin_arrivals, opera, prearrival_forms

logger = get_logger(module=__name__)

# Кнопки формы (spec 0033 §6): ночи и гости; больше — полем «другое».
NIGHT_CHOICES: Final = (1, 2, 3, 7)
GUEST_CHOICES: Final = (1, 2, 3, 4)

# Потолок «другого» числа ночей: опечатка не должна заселить на годы.
MAX_NIGHTS: Final = 90

# Номер со «/» ломает чат комнаты (#359); тот же текст — у «Переселить» в `checkin.js`.
ROOM_NUMBER_SLASH_MESSAGE: Final = "Номер комнаты — без знака «/»."

# Поздний выезд (spec 0060 §2.2): кнопки — расчётный час + 2, 4 и 6 ч; последний
# час — 23:00 того же дня (бот называет гостю час выезда целым, §2.1).
LATE_CHECKOUT_PRESET_OFFSETS: Final = (2, 4, 6)
LATEST_CHECKOUT_HOUR: Final = 23


class CheckinFormError(ValueError):
    """Ошибка ввода формы заселения: текст показывается пользователю под полем
    `field` — `room`, `nights` или `guests` (кабинет v3, #641)."""

    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class CheckinForm:
    """Разобранная форма «Заселить»."""

    room_number: str
    nights: int
    guests_count: int


def _parse_guests(guests: str, guests_custom: str) -> int:
    """Число гостей: «другое» побеждает кнопку, как у ночей."""
    custom = guests_custom.strip()
    if not custom:
        if guests not in {str(choice) for choice in GUEST_CHOICES}:
            raise CheckinFormError("Выберите число гостей кнопкой.", "guests")
        return int(guests)
    try:
        parsed = int(custom)
    except ValueError:
        raise CheckinFormError("Число гостей должно быть числом.", "guests") from None
    if not 1 <= parsed <= guests_api.MAX_GUESTS_PER_STAY:
        raise CheckinFormError(
            f"Число гостей — от 1 до {guests_api.MAX_GUESTS_PER_STAY}.", "guests"
        )
    return parsed


def parse_checkin_form(
    room: str, nights: str, nights_custom: str, guests: str, guests_custom: str = ""
) -> CheckinForm:
    """Разбор полей формы; «другое» число побеждает кнопку-радио."""
    room = room.strip()
    if not room or len(room) > 20:
        raise CheckinFormError("Укажите номер комнаты (до 20 символов).", "room")
    if not re.fullmatch(guests_api.ROOM_NUMBER_PATTERN, room):
        raise CheckinFormError(ROOM_NUMBER_SLASH_MESSAGE, "room")
    raw_nights = nights_custom.strip() or nights.strip()
    try:
        parsed_nights = int(raw_nights)
    except ValueError:
        raise CheckinFormError("Число ночей должно быть числом.", "nights") from None
    if not 1 <= parsed_nights <= MAX_NIGHTS:
        raise CheckinFormError(f"Число ночей — от 1 до {MAX_NIGHTS}.", "nights")
    return CheckinForm(
        room_number=room,
        nights=parsed_nights,
        guests_count=_parse_guests(guests, guests_custom),
    )


@dataclass(frozen=True)
class HotelTiming:
    """Пояс отеля, расчётный час и запас автовыезда — одним чтением конфига на страницу."""

    zone: tzinfo
    checkout_hour: int = DEFAULT_STAY_CHECKOUT_HOUR
    # None — автовыезд у отеля выключен (или конфига нет: джоба такого
    # тенанта не обходит, spec 0043 §2.2).
    auto_checkout_grace: timedelta | None = None
    # Интервал выгрузки Opera, минуты; None — отель заселяет вручную (spec 0058 §2.5).
    pms_interval_minutes: int | None = None
    # Ссылки заезда включены у отеля — листки по брони (spec 0101 §5).
    arrival_links: bool = False
    # Анкета до заезда включена у отеля — блок ресепшена (spec 0104 §5).
    prearrival_form: bool = False


async def hotel_timing(staff: StaffContext) -> HotelTiming:
    """Пояс, час и запас автовыезда; тенант без конфига — UTC, 12:00, без автовыезда."""
    try:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, staff.tenant_id)
    except AppError as error:
        if error.code != TENANT_NOT_CONFIGURED_ERROR_CODE:
            raise
        logger.warning("staff.checkin_zone_utc_fallback", error_code=error.code)
        return HotelTiming(zone=UTC)
    return HotelTiming(
        zone=config.tzinfo,
        checkout_hour=config.stay_checkout_hour,
        auto_checkout_grace=config.stay_auto_checkout_grace(),
        pms_interval_minutes=(
            config.pms_snapshot_interval_minutes if config.pms_source == "opera_report" else None
        ),
        arrival_links=config.prearrival.links_enabled,
        prearrival_form=config.prearrival.form_enabled,
    )


async def hotel_zone(staff: StaffContext) -> tzinfo:
    """Часовой пояс отеля; тенант без конфига — UTC (канон очереди), не отказ."""
    return (await hotel_timing(staff)).zone


def _at_hour(day: date, hour: int, zone: tzinfo) -> datetime:
    """`hour`:00 местной даты `day` по поясу отеля → UTC."""
    return datetime.combine(day, time(hour), tzinfo=zone).astimezone(UTC)


def checkout_at_utc(timing: HotelTiming, nights: int, *, now: datetime) -> datetime:
    """Момент выезда в UTC: сегодня (по отелю) + ночи, расчётный час отеля."""
    local_today = now.astimezone(timing.zone).date()
    return _at_hour(local_today + timedelta(days=nights), timing.checkout_hour, timing.zone)


def extended_checkout(
    current: datetime, timing: HotelTiming, nights: int, *, now: datetime
) -> datetime:
    """Новый срок «+N ночей»: к дате выезда, просроченному Stay — от сегодня.

    Час — расчётный час отеля, а не час прежнего срока (spec 0060 §2.1): поздний
    выезд — договорённость одного дня, и «до 16:00» на завтра показало бы
    хаускипингу чужое время; час, выставленный CLI `--check-out`, тоже сбрасывается.
    База — max(дата выезда, сегодня): «+1 ночь» просроченного на три дня Stay
    значит «до завтра», а не «до позавчера».
    """
    departure = current.astimezone(timing.zone).date()
    base = max(departure, now.astimezone(timing.zone).date())
    return _at_hour(base + timedelta(days=nights), timing.checkout_hour, timing.zone)


def checkout_on_departure_day(current: datetime, timing: HotelTiming, hour: int) -> datetime:
    """Поздний выезд и «Вернуть выезд в 12:00»: `hour`:00 в день выезда по отелю (spec 0060 §2.1).

    День — дата текущего срока: просроченный внутри запаса Stay получает поздний
    выезд на тот же день, давно просроченный — срок в прошлом (ERR-GUESTS-004).
    """
    return _at_hour(current.astimezone(timing.zone).date(), hour, timing.zone)


def is_late_checkout(stay: guests_api.StayRead, timing: HotelTiming) -> bool:
    """Поздний выезд вычисляется, флага нет: местное время срока позже расчётного часа."""
    return stay.check_out_at.astimezone(timing.zone).time() > time(timing.checkout_hour)


def late_checkout_hours(timing: HotelTiming) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Часы блока «Поздний выезд»: кнопки (расчётный + 2, 4, 6) и выбор «Другой час…»
    (расчётный + 1 … 23:00); позже 23:00 часа нет (spec 0060 §2.2)."""
    presets = tuple(
        timing.checkout_hour + offset
        for offset in LATE_CHECKOUT_PRESET_OFFSETS
        if timing.checkout_hour + offset <= LATEST_CHECKOUT_HOUR
    )
    return presets, tuple(range(timing.checkout_hour + 1, LATEST_CHECKOUT_HOUR + 1))


def late_checkout_note(stay: guests_api.StayRead, timing: HotelTiming) -> str | None:
    """Строка карточки при позднем выезде; None — выезд в расчётный час или раньше."""
    if not is_late_checkout(stay, timing):
        return None
    local = stay.check_out_at.astimezone(timing.zone)
    return f"Поздний выезд до {local:%H:%M} — чат гостя работает до этого часа."


def late_checkout_block(stay: guests_api.StayRead, timing: HotelTiming) -> dict[str, Any]:
    """Контекст блока «Поздний выезд» карточки Stay (spec 0060 §2.2)."""
    presets, hours = late_checkout_hours(timing)
    return {
        "presets": presets,
        "hours": hours,
        "note": late_checkout_note(stay, timing),
        "checkout_hour": timing.checkout_hour,
    }


def format_local(moment: datetime, zone: tzinfo) -> str:
    """Момент для показа персоналу — локальное время отеля."""
    return moment.astimezone(zone).strftime("%d.%m.%Y %H:%M")


def _day_and_time(moment: datetime, zone: tzinfo, now: datetime) -> str:
    """«в 14:00» сегодня по отелю, иначе «22.10 в 14:00»."""
    local = moment.astimezone(zone)
    clock = local.strftime("%H:%M")
    if local.date() == now.astimezone(zone).date():
        return f"в {clock}"
    return f"{local:%d.%m} в {clock}"


def auto_checkout_label(
    stay: guests_api.StayRead, timing: HotelTiming, now: datetime
) -> str | None:
    """Когда просроченный Stay закроется сам: «в 14:00»; None — автовыезда нет.

    Момент уже прошёл, а джоба ещё не дошла (интервал воркера) — «в ближайшие
    минуты», а не время в прошлом.
    """
    if timing.auto_checkout_grace is None:
        return None
    moment = stay.check_out_at + timing.auto_checkout_grace
    if moment <= now:
        return "в ближайшие минуты"
    return _day_and_time(moment, timing.zone, now)


def overdue_rows(
    stays: list[guests_api.StayRead], timing: HotelTiming, now: datetime
) -> list[dict[str, str | None]]:
    """Строки списка «Не выехали в срок» (spec 0043 §2.5)."""
    return [
        {
            "room_number": stay.room_number,
            "was_due": _day_and_time(stay.check_out_at, timing.zone, now),
            "auto_checkout": auto_checkout_label(stay, timing, now),
        }
        for stay in stays
    ]


def bind_link_url(tenant_slug: str, token: str) -> str:
    """Абсолютный URL ссылки привязки (в QR уходит полный адрес инсталляции)."""
    base = get_settings().public_base_url.rstrip("/")
    return f"{base}/w/{tenant_slug}/b/{token}"


def room_chat_url(tenant_slug: str, room_number: str) -> str:
    """Постоянный адрес веб-чата комнаты — содержимое комнатного QR (spec 0027 §3).

    Не секрет (ADR-008 §3): вход всё равно требует кода заселения. Комната —
    свободный ввод до 20 символов, поэтому кодируется целиком (`/`, пробел).
    Листок гостю печатает ссылку привязки (#354); этот адрес — для комнатных
    QR, которые печатаются пачкой на все номера (#226).
    """
    base = get_settings().public_base_url.rstrip("/")
    return f"{base}/g/{tenant_slug}/{quote(room_number, safe='')}"


def qr_svg(url: str) -> str:
    """Серверный SVG-QR (segno, spec 0033 §6) — инлайнится в карточку (CSP 'self').

    `light` — белая заливка ВНУТРИ картинки, вместе с зоной тишины: segno рисует
    модули жёстко чёрным (`stroke="#000"`), и в тёмной теме код без своей
    подложки не сканируется — то есть ломается заселение, а не оформление.
    Подложка живёт в SVG, а не в CSS, чтобы не зависеть ни от темы, ни от того,
    какие селекторы понимает браузер персонала; `fill` — атрибут, а не
    инлайн-стиль, поэтому CSP страницы (`style-src 'self'`) не при чём.

    `viewBox` вместо `width`/`height` (`omitsize`): без него CSS-ширина не
    масштабирует рисунок, а размер задаёт CSS — на экране по ширине карточки,
    на печатном листке в миллиметрах.
    """
    return segno.make(url, error="m").svg_inline(scale=4, light="#ffffff", omitsize=True)


async def stay_card(
    staff: StaffContext,
    stay: guests_api.StayRead,
    zone: tzinfo,
    *,
    access_code: str | None = None,
    bind_token: str | None = None,
    timing: HotelTiming | None = None,
    pms: guests_api.PmsStatus | None = None,
) -> dict[str, Any]:
    """Контекст карточки Stay для шаблона.

    `access_code` и `bind_token` есть ТОЛЬКО сразу после заселения/выпуска —
    в БД лежат хэши, сервер их не восстановит; карточка по поиску комнаты
    показывает кнопки выпуска вместо значений. Тот же `qr_svg` уходит и на
    печатный листок гостю (spec 0033 §6).

    `timing` — для строки «выезд оформится сам …» у просроченного Stay (spec
    0043 §2.5) и для блока «Поздний выезд» (spec 0060 §2.2); без него ни того,
    ни другого нет. `pms` — для строки об Opera (spec 0058 §2.5); без него строки нет.
    Со ссылками заезда у отеля карточка говорит и о входе по листку брони (spec 0101 §5).
    """
    now = utc_now()
    overdue = stay.check_out_at <= now
    return {
        "late_checkout": late_checkout_block(stay, timing) if timing is not None else None,
        "stay_id": str(stay.id),
        "room_number": stay.room_number,
        "guests_count": stay.guests_count,
        "check_out_local": format_local(stay.check_out_at, zone),
        "overdue": overdue,
        "auto_checkout": (
            auto_checkout_label(stay, timing, now) if overdue and timing is not None else None
        ),
        "bindings_count": await guests_api.count_stay_sessions(stay.id),
        "access_code": guests_api.format_access_code(access_code) if access_code else None,
        "qr_svg": qr_svg(bind_link_url(staff.tenant_slug, bind_token)) if bind_token else None,
        "pms_note": opera.card_note(stay, pms),
        "entered_by_slip": (
            timing is not None
            and timing.arrival_links
            and await arrival_slips.entered_by_slip(stay)
        ),
        # Метка «хвост» (spec 0103 §5): у проживания есть открытый хвост передачи смены.
        "tails_href": (
            f"/staff/{staff.tenant_slug}/handover?tab=tails"
            if stay.id in await handover_api.stays_with_open_tails([stay.id])
            else None
        ),
    }


async def build_checkin_context(
    staff: StaffContext,
    room_query: str | None,
    *,
    flash: str | None = None,
    day_query: str | None = None,
) -> dict[str, Any]:
    """Контекст страницы: карточка занятой комнаты или форма заселения.

    Вызывается внутри контекста тенанта запроса (звено TenantResolver) —
    `guests_api` читает под RLS. `?room=` без активного Stay — та же форма
    с подсказкой «свободна» (поиск и заселение — один ввод, spec 0033 §6).
    `day_query` — день блока «Заселены за день» (`?day=`); блок — только при форме.
    """
    context: dict[str, Any] = {
        "display_name": staff.display_name,
        "tenant_name": staff.tenant_name,
        "tenant_slug": staff.tenant_slug,
        "night_choices": NIGHT_CHOICES,
        "guest_choices": GUEST_CHOICES,
        "room_query": (room_query or "").strip(),
        "card": None,
        "free_room": None,
        "flash": flash,
        "error": None,
        "actions_endpoint": f"/staff/{staff.tenant_slug}/api/stays",
        "overdue": [],
        "pms_strip": None,
        "arrivals_strip": None,
        "pms_discrepancies": [],
        "arrivals": None,
        "slips": None,
        "forms": None,
    }
    timing = await hotel_timing(staff)
    context["checkout_hour"] = timing.checkout_hour
    pms = await opera.read_status(timing.pms_interval_minutes)
    if context["room_query"]:
        stay = await guests_api.find_active_stay(context["room_query"])
        if stay is not None:
            context["card"] = await stay_card(staff, stay, timing.zone, timing=timing, pms=pms)
            return context
        context["free_room"] = context["room_query"]
    now = utc_now()
    if pms is not None:
        context["pms_strip"] = opera.strip_text(pms, timing.zone, now)
        context["pms_discrepancies"] = opera.discrepancy_rows(pms)
        stale_since = await prearrival_api.arrivals_report_stale_since()
        context["arrivals_strip"] = opera.arrivals_strip_text(stale_since, timing.zone, now)
    if timing.arrival_links:
        context["slips"] = await arrival_slips.panel_context()
    today = now.astimezone(timing.zone).date()
    if timing.prearrival_form and prearrival_forms.can_open(staff):
        context["forms"] = await prearrival_forms.panel_context(staff, today)
    context["overdue"] = overdue_rows(await guests_api.list_overdue_stays(now=now), timing, now)
    day = checkin_arrivals.parse_arrivals_day(day_query, today=today)
    arrivals = await guests_api.list_stays_checked_in_between(
        _at_hour(day, 0, timing.zone), _at_hour(day + timedelta(days=1), 0, timing.zone)
    )
    context["arrivals"] = checkin_arrivals.arrivals_context(
        arrivals, day=day, tenant_slug=staff.tenant_slug, zone=timing.zone, now=now
    )
    return context


async def get_active_stay_or_404(stay_id: uuid.UUID) -> guests_api.StayRead:
    """Stay для JSON-действий карточки; закрытый/чужой — 404 кодом домена."""
    stay = await guests_api.get_active_stay(stay_id)
    if stay is None:
        raise AppError(
            code=guests_api.ERR_GUESTS_STAY_NOT_FOUND,
            message=f"Active stay {stay_id} does not exist",
            status_code=404,
        )
    return stay
