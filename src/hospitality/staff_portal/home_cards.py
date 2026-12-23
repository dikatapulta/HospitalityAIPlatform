"""Карточки «Обзора»: день отеля, заявки, уборка и кольцо ожидания (#1683).

Только раскладка чисел, которые главная уже получает от владельцев данных (`home.py`):
своих запросов, кроме заездов и доски уборки, здесь нет, правил — тоже. Просрочку решает
`queue.is_overdue`, шаги уборки и их названия — `turnovers.board_counts`.

Доли полосы и дуги считаются здесь, а не в шаблоне: ширину CSP не пускает атрибутом
`style`, поэтому они уходят числами в атрибуты SVG.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Final

from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig
from hospitality.shared.humanize import plural
from hospitality.staff_portal import queue, turnovers

CLEANING_EMPTY: Final = "Сейчас номеров в уборке нет"
READY_LABEL: Final = "Готовы сегодня"
_READY_TONE: Final = "ready"

# Цвет доли по шагу доски (home.css, .home-tone-*): срочный номер — красным (spec 0062 §2),
# дальше по ходу работы — от голубого к зелёному.
_STEP_TONES: Final = {
    turnovers.URGENT_KEY: "urgent",
    turnovers.TurnoverStatus.REPORTED.value: "reported",
    turnovers.TurnoverStatus.INSPECTED.value: "inspected",
    turnovers.TurnoverStatus.CLEANING.value: "cleaning",
    turnovers.TurnoverStatus.CLEANED.value: "cleaned",
}
# Просвет между долями полосы, % её ширины (~2 px на карточке).
_STACK_GAP: Final = 0.7


def requests_card(
    *,
    open_count: int,
    new_count: int,
    late_count: int | None,
    oldest_late: requests_api.ServiceRequestRead | None,
    urgent_count: int,
    now: datetime,
) -> dict[str, Any]:
    """«Заявки»: сколько открыто, новых и в работе, метка «Просрочено».

    `late_count` None — у отеля нет срока ответа: ни метки, ни строки под числами, ноль
    читался бы как «сроки соблюдены». «Укладываются в срок» — только без невзятых
    срочных (#1223)."""
    foot = None
    if late_count is not None:
        if oldest_late is not None:
            who = f"№{oldest_late.room_number}" if oldest_late.room_number else "заявка"
            foot = f"Дольше всех ждёт {who}: {queue.age_label(oldest_late.created_at, now)}"
        elif urgent_count:
            foot = f"Срочных не взято: {urgent_count}"
        else:
            foot = "Все заявки укладываются в срок"
    return {
        "late": late_count,
        "open": open_count,
        "new": new_count,
        "progress": open_count - new_count,
        "foot": foot,
    }


async def day_card(href: str, local_now: datetime) -> dict[str, Any]:
    """«Сегодня в отеле»: заезды и выезды по местному дню отеля.

    Оба числа — по живущим сейчас (`checked_in`): выехавший уже не «выезжает
    сегодня»; гость, заселённый и выселенный в один день, в заезды не
    попадает — для гостиницы без дневных номеров это пренебрежимо, а лишнего
    запроса к модулю guests ради него не заводим. Броней у нас нет (с Opera не
    связаны), поэтому заезд — это уже заселённый сегодня гость.
    """
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    stays = await guests_api.list_active_stays()
    arrived = sum(1 for stay in stays if day_start <= stay.check_in_at < day_end)
    leaving = sum(1 for stay in stays if day_start <= stay.check_out_at < day_end)
    return {
        "href": href,
        "arrived": arrived,
        "arrived_unit": plural(arrived, "заезд", "заезда", "заездов"),
        "leaving": leaving,
        "leaving_unit": plural(leaving, "выезд", "выезда", "выездов"),
    }


async def cleaning_card(href: str, config: TenantConfig | None) -> dict[str, Any]:
    """«Уборка после выезда» (#606): непустые шаги доски и готовые сегодня — одной полосой."""
    steps, ready_today = await turnovers.board_counts(config)
    in_work = sum(count for _, _, count in steps)
    parts = [(_STEP_TONES.get(key, "muted"), title, count) for key, title, count in steps]
    parts.append((_READY_TONE, READY_LABEL, ready_today))
    return {
        "href": href,
        "value": in_work,
        "unit": plural(in_work, "номер в работе", "номера в работе", "номеров в работе"),
        "legend": [{"tone": tone, "label": title, "value": count} for tone, title, count in parts],
        "stack": stack([(tone, count) for tone, _, count in parts]),
        "empty": CLEANING_EMPTY,
    }


def stack(parts: list[tuple[str, int]]) -> list[dict[str, Any]]:
    """Доли полосы в процентах ширины: начало и ширина каждой непустой части."""
    shown = [(tone, count) for tone, count in parts if count]
    total = sum(count for _, count in shown)
    room = 100 - _STACK_GAP * (len(shown) - 1)
    segments = []
    start = 0.0
    for tone, count in shown:
        width = room * count / total
        segments.append({"tone": tone, "x": round(start, 2), "width": round(width, 2)})
        start += width + _STACK_GAP
    return segments


def wait_ring(since: datetime, now: datetime, deadline: timedelta | None) -> dict[str, Any]:
    """Кольцо ожидания невзятой заявки: число с единицей и какая доля срока отеля прошла.

    Срока нет (напоминания выключены, конфига нет) — `share` None: кольцо без дуги."""
    label = queue.age_label(since, now)
    value, _, unit = label.partition(" ")
    if now - since < timedelta(minutes=1):  # «только что» в кольцо не влезает
        value, unit = "<1", "мин"
    share = None
    if deadline is not None:
        share = 100 if now - since >= deadline else max(0, int((now - since) / deadline * 100))
    return {"value": value, "unit": unit, "share": share}
