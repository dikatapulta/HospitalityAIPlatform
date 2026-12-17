"""Раздел «Табель»: кто его видит и правит, отметка доступа в «Сотрудниках» (spec 0096 §6, §8).

Раздел открывает не уровень (`StaffRole`), а отметка `timesheet_access` на членстве:
`keeper` «ведёт табель» — правит работников, графики и номера терминала; `viewer` «смотрит
и скачивает». Отметки нет — раздела нет (404, как неизвестный адрес): у менеджера и
у суперадмина тоже, если её не поставили, — суперадмину её не ставят вовсе. Смотрящий
правит — 403 `ERR-AUTH-003`. Отметку берёт `StaffContext` из членства на каждом запросе:
снятая закрывает раздел следующим же запросом.

Отметку ставит и снимает суперадмин кнопками карточки сотрудника (`team_actions`); менеджер
видит пометку. Экраны — `timesheet_views.py`, страницы — `timesheet_pages.py`, действия —
`timesheet_api.py`, файлы вкладки «Сверка» — `timesheet_files_api.py` и `timesheet_reconcile.py`.
Тексты — запись founder-review PR #1474 и PR этой задачи.
"""

from __future__ import annotations

from typing import Final

from fastapi import HTTPException, Request

from hospitality.platform import staff_auth
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import MembershipStatus, StaffRole, UserStatus
from hospitality.platform.staff_auth import ERR_AUTH_FORBIDDEN, StaffContext
from hospitality.platform.staff_team import TenantMemberView
from hospitality.platform.timesheet_access import TimesheetAccess
from hospitality.shared.errors import AppError
from hospitality.staff_portal import queue
from hospitality.staff_portal.browser import require_json_same_origin, require_upload_same_origin

NAV_TITLE: Final = "Табель"
PAGE_SUB: Final = "Отработанное время по отметкам терминалов"

# Пометка в «Сотрудниках» — её видят менеджеры (spec 0096 §8).
TEAM_NOTES: Final = {
    TimesheetAccess.KEEPER: "ведёт табель",
    TimesheetAccess.VIEWER: "смотрит табель",
}
TEAM_SET_KEEPER: Final = "Дать вести табель"
TEAM_SET_VIEWER: Final = "Дать смотреть табель"
TEAM_ONLY_VIEW: Final = "Только смотреть табель"
TEAM_REMOVE: Final = "Снять доступ к табелю"
TEAM_CONFIRMS: Final = {
    TimesheetAccess.KEEPER: (
        "{name} будет вести табель: видеть отметки и дни всех работников, исправлять дни "
        "и закрывать месяц. Ставьте только по приказу отеля."
    ),
    TimesheetAccess.VIEWER: (
        "{name} будет видеть табель всех работников и скачивать его, без права исправлять. "
        "Ставьте только по приказу отеля."
    ),
    None: "Снять доступ к табелю? {name} больше не увидит раздел «Табель».",
}


# Уровень раздела не открывает и не закрывает: любой уровень, дальше решает отметка.
_any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)


def section_on(config: TenantConfig | None) -> bool:
    """Раздел включён у отеля (`timesheet_enabled`, spec 0096 §2); отель без конфига — нет."""
    return config is not None and config.timesheet_enabled


async def require_view(staff: StaffContext) -> TenantConfig:
    """Конфиг отеля, если раздел включён и у сотрудника есть отметка; иначе 404."""
    config = await queue.tenant_config(staff)
    if config is None or not section_on(config) or staff.timesheet_access is None:
        raise HTTPException(status_code=404)
    return config


def can_edit(staff: StaffContext) -> bool:
    return staff.timesheet_access is TimesheetAccess.KEEPER


async def keeper_action(request: Request) -> tuple[StaffContext, TenantConfig]:
    """Действие раздела: CSRF-щит, любой уровень, отметка; смотрящему — 403."""
    require_json_same_origin(request)
    return await _keeper(request)


async def keeper_upload(request: Request) -> tuple[StaffContext, TenantConfig]:
    """Загрузка файла («Сверка», список работников): CSRF-щит multipart, дальше — как
    `keeper_action`.

    Тело маршрут читает только после этой проверки (канон `platform/upload_form.py`)."""
    require_upload_same_origin(request)
    return await _keeper(request)


async def _keeper(request: Request) -> tuple[StaffContext, TenantConfig]:
    staff = await _any_role(request)
    config = await require_view(staff)
    if not can_edit(staff):
        raise AppError(
            code=ERR_AUTH_FORBIDDEN,
            message="Only a timesheet keeper can change the timesheet",
            status_code=403,
        )
    return staff, config


def team_note(member: TenantMemberView, *, active: bool) -> str | None:
    if not active or member.timesheet_access is None:
        return None
    return TEAM_NOTES[member.timesheet_access]


def team_actions(member: TenantMemberView, *, section: bool) -> list[dict[str, str]]:
    """Кнопки суперадмина у карточки (вызывающий уже отсёк себя и суперадмина).

    Дать доступ — действующему и при включённом разделе; снять — всегда, и с отключённого."""
    active = (
        member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
    )
    current = member.timesheet_access
    targets: list[tuple[TimesheetAccess | None, str]] = []
    if active and section:
        if current is not TimesheetAccess.KEEPER:
            targets.append((TimesheetAccess.KEEPER, TEAM_SET_KEEPER))
        if current is None:
            targets.append((TimesheetAccess.VIEWER, TEAM_SET_VIEWER))
        elif current is TimesheetAccess.KEEPER:
            targets.append((TimesheetAccess.VIEWER, TEAM_ONLY_VIEW))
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
