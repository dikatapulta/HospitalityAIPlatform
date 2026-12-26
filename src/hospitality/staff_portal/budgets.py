"""Раздел «Бюджеты»: кто его видит, отметка доступа в «Сотрудниках» (spec 0093 §6, §8).

Раздел открывает не уровень (`StaffRole`), а отметка `budget_access` на членстве
(`controller` ведёт справочники и лимиты, `viewer` смотрит) или распорядительство
подразделением. Ни того ни другого — раздела нет (404, как неизвестный адрес), у менеджера
и суперадмина тоже; выключен флаг отеля `budgets_enabled` — 404 всем. Кто что может внутри,
решает модуль `budgets` по базе на каждом действии: чужое и запрещённое отвечают
ERR-BUDGET-001 (404), поэтому здесь только флаг, CSRF-щит и «есть ли раздел».

Отметку ставит и снимает суперадмин кнопками карточки сотрудника (`team_actions`), менеджер
видит пометку. Экраны — `budgets_views.py`, `budgets_reconcile.py`, страницы —
`budgets_pages.py`, действия — `budgets_api.py`, `budgets_expenses_api.py`. Тексты — spec 0093
§8 и записи founder-review серии #1317.
"""

from __future__ import annotations

from typing import Final

from fastapi import HTTPException, Request

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform import staff_auth
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import BudgetAccess, MembershipStatus, StaffRole, UserStatus
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import TenantMemberView
from hospitality.staff_portal import queue
from hospitality.staff_portal.browser import require_json_same_origin, require_upload_same_origin

NAV_TITLE: Final = "Бюджеты"
PAGE_SUB: Final = "Лимиты подразделений, закупки и остаток"

# Пометка в «Сотрудниках» — её видят менеджеры (spec 0093 §6).
TEAM_NOTES: Final = {
    BudgetAccess.CONTROLLER: "контролёр бюджета",
    BudgetAccess.VIEWER: "наблюдатель бюджета",
}
TEAM_SET_CONTROLLER: Final = "Сделать контролёром бюджета"
TEAM_SET_VIEWER: Final = "Дать смотреть бюджеты"
TEAM_ONLY_VIEW: Final = "Только смотреть бюджеты"
TEAM_REMOVE: Final = "Снять доступ к бюджетам"
TEAM_CONFIRMS: Final = {
    BudgetAccess.CONTROLLER: (
        "{name} станет контролёром бюджета: будет задавать лимиты подразделений, переносить "
        "их и вести справочники. Ставьте только по приказу отеля."
    ),
    BudgetAccess.VIEWER: (
        "{name} будет видеть бюджеты и закупки всех подразделений, без права менять. "
        "Ставьте только по приказу отеля."
    ),
    None: (
        "Снять доступ к бюджетам? {name} больше не увидит бюджеты всех подразделений — "
        "только свои, если распоряжается подразделением."
    ),
}

# Уровень раздела не открывает и не закрывает: любой уровень, дальше решает модуль.
_any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)


def section_on(config: TenantConfig | None) -> bool:
    """Раздел включён у отеля (`budgets_enabled`, spec 0093 §2); отель без конфига — нет."""
    return config is not None and config.budgets_enabled


async def nav_open(staff: StaffContext, config: TenantConfig | None) -> bool:
    """Пункт меню: раздел включён и у сотрудника есть отметка или подразделение. Выключен —
    базу не спрашиваем: у отеля без бюджетов страница не платит лишним запросом."""
    return section_on(config) and await budgets_api.has_budget_access(staff)


async def require_view(staff: StaffContext) -> TenantConfig:
    """Конфиг отеля, если раздел включён и он у сотрудника есть; иначе 404."""
    config = await queue.tenant_config(staff)
    if config is None or not await nav_open(staff, config):
        raise HTTPException(status_code=404)
    return config


async def section_action(request: Request) -> StaffContext:
    """Действие раздела: CSRF-щит, любой уровень, флаг отеля. Право на само действие
    (контролёр, своё подразделение) проверяет модуль — ERR-BUDGET-001."""
    require_json_same_origin(request)
    return await _member(request)


async def controller_upload(request: Request) -> StaffContext:
    """Загрузка файла раздела («Загрузить оплаты»): CSRF-щит multipart, флаг отеля и отметка
    контролёра — до чтения тела (канон `platform/upload_form.py`): большой файл не читается от
    того, кому его загружать нельзя."""
    require_upload_same_origin(request)
    staff = await _member(request)
    (await budgets_api.budget_viewer(staff)).require_controller()
    return staff


async def _member(request: Request) -> StaffContext:
    staff = await _any_role(request)
    if not section_on(await queue.tenant_config(staff)):
        raise HTTPException(status_code=404)
    return staff


def team_note(member: TenantMemberView, *, active: bool) -> str | None:
    if not active or member.budget_access is None:
        return None
    return TEAM_NOTES[member.budget_access]


def team_actions(member: TenantMemberView, *, section: bool) -> list[dict[str, str]]:
    """Кнопки суперадмина у карточки (вызывающий уже отсёк себя и суперадмина).

    Дать доступ — действующему и при включённом разделе; снять — всегда, и с отключённого."""
    active = (
        member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
    )
    current = member.budget_access
    targets: list[tuple[BudgetAccess | None, str]] = []
    if active and section:
        if current is not BudgetAccess.CONTROLLER:
            targets.append((BudgetAccess.CONTROLLER, TEAM_SET_CONTROLLER))
        if current is None:
            targets.append((BudgetAccess.VIEWER, TEAM_SET_VIEWER))
        elif current is BudgetAccess.CONTROLLER:
            targets.append((BudgetAccess.VIEWER, TEAM_ONLY_VIEW))
    if current is not None:
        targets.append((None, TEAM_REMOVE))
    return [
        {
            "access": access.value if access is not None else "",
            "label": label,
            "confirm": TEAM_CONFIRMS[access].format(name=member.display_name),
        }
        for access, label in targets
    ]
