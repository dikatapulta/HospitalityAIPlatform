"""Панель оператора: чек-лист «До первого гостя» подключённого отеля (spec 0097 §6).

Пункты шага 6 рунбука `tenant-onboarding.md` по живым данным: конфиг отеля, членства
(`operator_hotels.staff_by_service`, `operator_manager`) и службы отеля — `requests_api`
под контекстом отеля. В пунктах только числа, ключи и названия служб: имён сотрудников,
текстов справочника и данных гостей здесь нет (§2 «Права»).

`build_checklist` — без запросов к БД: страница и тесты зовут её с готовыми данными.
Ссылки пункта — вид (`ChecklistLink`) и шаг, адрес собирает страница: пути панели живут
в `operator_pages`, а «Отели» оттуда же зовут `checklist_progress`.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping, Sequence
from typing import Final

from pydantic import BaseModel

from hospitality.modules.requests import api as requests_api
from hospitality.platform import operator_hotels, operator_manager
from hospitality.platform.config import (
    TENANT_CONFIG_INVALID_ERROR_CODE,
    TenantConfig,
    load_tenant_config,
)
from hospitality.platform.operator_hotels import OperatorHotel
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.humanize import plural
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Шаги мастера, на которых правится пункт (`operator_form.STEPS`, с единицы).
_STEP_HOTEL: Final = 1
_STEP_ROOMS: Final = 3
_STEP_RECEPTION: Final = 4

# Тексты — founder-review 2026-12-16-pr1194-operator-panel («До первого гостя»).
NO_STAFF: Final = "нет никого — заявки увидит только менеджер"
_TELEGRAM_ONLY: Final = "Только в Telegram"


class ManagerState(enum.StrEnum):
    """Пункт «Менеджер»: вошёл (активное членство), приглашение ждёт или нет никого."""

    ACTIVE = "active"
    INVITED = "invited"
    NONE = "none"


class ChecklistLink(enum.StrEnum):
    """Куда ведёт ссылка пункта: шаг профиля, шаг 5 «Менеджер» или лист QR."""

    PROFILE = "profile"
    MANAGER = "manager"
    ROOM_QR = "room_qr"


class ServiceStaff(BaseModel):
    """Строка пункта «Сотрудники по службам»: служба и сколько в ней людей."""

    name: str
    count: int


class ChecklistItem(BaseModel):
    """Пункт чек-листа. `by_manager` — делает менеджер отеля в кабинете, иначе оператор."""

    title: str
    done: bool
    detail: str
    by_manager: bool = False
    link: ChecklistLink | None = None
    link_text: str = ""
    step: int | None = None
    services: list[ServiceStaff] = []


class Checklist(BaseModel):
    items: list[ChecklistItem]

    @property
    def done_count(self) -> int:
        return sum(item.done for item in self.items)


async def hotel_checklist(hotel: OperatorHotel) -> Checklist:
    """Чек-лист подключённого отеля; дрейф конфига — ERR-PLATFORM-006, как у профиля."""
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, hotel.tenant_id)
    with tenant_context(hotel.tenant_id):
        categories = await requests_api.list_categories()
    staff = await operator_hotels.staff_by_service(hotel.tenant_id)
    return build_checklist(config, categories, staff=staff, manager=await _manager_state(hotel))


async def checklist_progress(hotel: OperatorHotel) -> Checklist | None:
    """Чек-лист для строки «Отелей»; конфиг не читается — None: беда одного отеля
    не роняет список (как дата в `operator_hotels.list_hotels`)."""
    try:
        return await hotel_checklist(hotel)
    except AppError as error:
        if error.code != TENANT_CONFIG_INVALID_ERROR_CODE:
            raise
    logger.warning("operator.checklist_config_unreadable", tenant_id=str(hotel.tenant_id))
    return None


async def _manager_state(hotel: OperatorHotel) -> ManagerState:
    if await operator_manager.has_active_manager(hotel.tenant_id):
        return ManagerState.ACTIVE
    invites = await operator_manager.manager_invites(hotel.tenant_id)
    waiting = any(not invite.expired for invite in invites)
    return ManagerState.INVITED if waiting else ManagerState.NONE


def build_checklist(
    config: TenantConfig,
    categories: Sequence[requests_api.RequestCategoryRead],
    *,
    staff: Mapping[str, int],
    manager: ManagerState,
) -> Checklist:
    """Восемь пунктов §6 в порядке шага 6 рунбука."""
    names = {category.key: category.name for category in categories}
    rooms = len(config.hotel_rooms)
    facts = len(config.active_hotel_facts())
    services = [
        ServiceStaff(name=category.name, count=staff.get(category.key, 0))
        for category in categories
    ]
    return Checklist(
        items=[
            ChecklistItem(
                title="Профиль",
                done=bool(config.reception_phone),
                detail=(
                    "пояс, язык и телефон ресепшена заданы"
                    if config.reception_phone
                    else "телефон ресепшена не задан — гость не увидит, куда звонить"
                ),
                link=ChecklistLink.PROFILE,
                link_text="Профиль отеля",
                step=_STEP_RECEPTION if not config.reception_phone else _STEP_HOTEL,
            ),
            _escalation_item(config, names),
            ChecklistItem(
                title="Собственник данных гостей",
                done=config.data_owner is not None,
                detail="задан" if config.data_owner else "не задан: согласие гостя неполное",
                link=ChecklistLink.PROFILE,
                link_text="Профиль отеля",
                step=_STEP_HOTEL,
            ),
            _manager_item(manager),
            ChecklistItem(
                title="Сотрудники по службам",
                done=bool(services) and all(row.count for row in services),
                detail=(
                    "в каждой службе есть люди"
                    if services and all(row.count for row in services)
                    else "приглашает менеджер отеля в «Сотрудниках»"
                ),
                by_manager=True,
                services=services,
            ),
            ChecklistItem(
                title="Справочник",
                done=facts > 0,
                detail=(
                    f"заполнено {facts} {plural(facts, 'тема', 'темы', 'тем')}, "
                    "заполняет менеджер отеля"
                    if facts
                    else "не заполнен — бот ответит гостю «не знаю»; заполняет менеджер отеля"
                ),
                by_manager=True,
            ),
            ChecklistItem(
                title="Номера",
                done=rooms > 0,
                detail=str(rooms) if rooms else "не заданы",
                link=ChecklistLink.PROFILE,
                link_text="Номера отеля",
                step=_STEP_ROOMS,
            ),
            ChecklistItem(
                title="QR в номерах",
                done=rooms > 0,
                detail="напечатать лист и расставить по номерам" if rooms else "сначала номера",
                link=ChecklistLink.ROOM_QR if rooms else None,
                link_text="Лист QR на все номера" if rooms else "",
            ),
        ]
    )


def _escalation_item(config: TenantConfig, names: Mapping[str, str]) -> ChecklistItem:
    key = config.escalation_category_key
    if config.escalation_telegram_only:
        detail = _TELEGRAM_ONLY
    elif key is not None:
        detail = f"служба «{names.get(key, key)}»"
    else:
        detail = "не выбрано"
    return ChecklistItem(
        title="Куда идёт гость, которому нужен человек",
        done=config.escalation_telegram_only or key is not None,
        detail=detail,
        link=ChecklistLink.PROFILE,
        link_text="Профиль отеля",
        step=_STEP_RECEPTION,
    )


def _manager_item(manager: ManagerState) -> ChecklistItem:
    detail = {
        ManagerState.ACTIVE: "вошёл",
        ManagerState.INVITED: "приглашение ждёт",
        ManagerState.NONE: "нет",
    }[manager]
    return ChecklistItem(
        title="Менеджер",
        done=manager is ManagerState.ACTIVE,
        detail=detail,
        link=None if manager is ManagerState.ACTIVE else ChecklistLink.MANAGER,
        link_text="" if manager is ManagerState.ACTIVE else "Пригласить менеджера",
    )
