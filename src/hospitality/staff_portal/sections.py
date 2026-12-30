"""Прямые адреса разделов вне набора отеля (spec 0087 §2, #1215) — одно место на кабинет.

Меню лишь прячет ссылку (`shell.nav_items`), поэтому страницу и действия раздела вне набора
закрывает `require_section_open` — зависимость всего роутера кабинета (`router.py`): тот же
404, что у раздела с выключенным флагом. Какой раздел у адреса — по сегменту после отеля
(таблицы ниже); новый маршрут без строки здесь валит `tests/test_sections.py`, а под набором
закрыт. Адрес — из пути запроса, как у резолвера тенанта, а не из шаблона маршрута: у
вложенного роутера FastAPI кладёт в scope шаблон без префикса родителя.

Контекст тенанта к этому моменту поставил резолвер (живая сессия с членством в отеле); его
нет — маршрут сам ответит 401 или 403 (`require_role`), здесь решать нечего. Берётся именно
он, а не `StaffContext`: с ним `require_role` сверяет отель действия.
"""

from __future__ import annotations

from typing import Final

from fastapi import HTTPException, Request

from hospitality.platform import cabinet_sections
from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.platform.staff_auth import TENANT_SLUG_PATH_PARAM
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id_or_none
from hospitality.staff_portal.queue import hotel_config

logger = get_logger(module=__name__)

# «/staff/<отель>» — первые сегменты любого адреса отеля; дальше — адрес внутри отеля.
_HOTEL_SEGMENTS: Final = 2

# Первый сегмент страницы → её раздел; действия раздела называются так же (`/api/memos/…`).
_PAGES: Final[dict[str, CabinetSection]] = {
    "requests": CabinetSection.REQUESTS,
    "checkin": CabinetSection.CHECKIN,
    "conversations": CabinetSection.CONVERSATIONS,
    "complaints": CabinetSection.COMPLAINTS,
    "turnovers": CabinetSection.TURNOVERS,
    "rooms": CabinetSection.ROOMS,
    "floors": CabinetSection.FLOORS,
    "lost-found": CabinetSection.LOST_FOUND,
    "handover": CabinetSection.HANDOVER,
    "catalog": CabinetSection.CATALOG,
    "act-requests": CabinetSection.ACT_REQUESTS,
    "mentor": CabinetSection.MENTOR,
    "welcome": CabinetSection.WELCOME,
    "showroom": CabinetSection.SHOWROOM,
    "sales": CabinetSection.SALES,
    "sales-sheets": CabinetSection.SALES_SHEETS,
    "reviews": CabinetSection.REVIEWS,
    "ideas": CabinetSection.IDEAS,
    "memos": CabinetSection.MEMOS,
    "timesheet": CabinetSection.TIMESHEET,
    "budgets": CabinetSection.BUDGETS,
    "summary": CabinetSection.SUMMARY,
    "knowledge": CabinetSection.KNOWLEDGE,
    "chat-look": CabinetSection.CHAT_LOOK,
    "changes": CabinetSection.CHANGES,
    "stats": CabinetSection.STATS,
    "report": CabinetSection.REPORT,
    "team": CabinetSection.TEAM,
    "demo-data": CabinetSection.DEMO_DATA,
}

# Действия со своим именем после `/api/`. Путь номера двигают и доска выездов, и «Номера»
# (spec 0061 §4) — хватает любого открытого.
_ACTIONS: Final[dict[str, tuple[CabinetSection, ...]]] = {
    "orders": (CabinetSection.REQUESTS,),
    "bookings": (CabinetSection.REQUESTS,),
    "stays": (CabinetSection.CHECKIN,),
    "turnovers": (CabinetSection.TURNOVERS, CabinetSection.ROOMS),
}

# Общее кабинета: главная, двери входа, сессия, подписки пуша, плашки о привязке
# устройства и «гостю не ушло сообщение» (spec 0102 §4.2), экран самого набора
# (`hotel_sections.py`, только суперадмин), «Помощник» (кнопка на каждой странице
# и «Без ответа» суперадмина, spec 0094), «Сообщить о проблеме» (ссылка в подвале
# каждой страницы и список суперадмина, spec 0097), знак отеля и манифест приложения
# (они в голове каждой страницы, spec 0115) и сигнал — он сам молчит о
# закрытых разделах (`signal.build_signal`).
_COMMON_PAGES: Final = frozenset(
    {
        "",
        "login",
        "superadmin",
        "sections",
        "help",
        "problem",
        "mark",
        "manifest.webmanifest",
    }
)
_COMMON_ACTIONS: Final = frozenset(
    {
        "session",
        "push",
        "passkey-notice",
        "guest-undelivered",
        "sections",
        "help",
        "cabinet-mark",
    }
)
_SIGNAL: Final = ["api", "requests", "signal"]


def sections_of(path: str) -> tuple[CabinetSection, ...] | None:
    """Разделы адреса отеля (хватает одного открытого); None — общий адрес кабинета.

    Пустой кортеж — адреса нет в таблицах: под набором он закрыт.
    """
    segments = path.strip("/").split("/")[_HOTEL_SEGMENTS:]
    is_action = segments[:1] == ["api"]
    name = (segments[1:2] if is_action else segments[:1]) or [""]
    common = _COMMON_ACTIONS if is_action else _COMMON_PAGES
    if name[0] in common or segments == _SIGNAL:
        return None
    if is_action and name[0] in _ACTIONS:
        return _ACTIONS[name[0]]
    section = _PAGES.get(name[0])
    return () if section is None else (section,)


async def require_section_open(request: Request) -> None:
    """Зависимость роутера кабинета: раздел адреса вне набора отеля — 404."""
    tenant_id = current_tenant_id_or_none()
    if tenant_id is None or TENANT_SLUG_PATH_PARAM not in request.path_params:
        return
    sections = sections_of(request.scope["path"])
    if sections is None:
        return
    config = await hotel_config(tenant_id)
    if not cabinet_sections.has_set(config):
        return
    if cabinet_sections.open_sections(config).isdisjoint(sections):
        logger.info("staff.section_closed", sections=[section.value for section in sections])
        raise HTTPException(status_code=404)
