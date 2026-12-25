"""Раздел «Продажи» в кабинете: кто его видит, общие надписи, отметка доступа в «Сотрудниках»
(spec 0098 §9, spec 0108 §3, #1513).

Раздел открывает не уровень (`StaffRole`), а отметка `sales_access` на членстве (канон
`timesheet.py`): нет отметки или раздел выключен у отеля (`TenantConfig.sales_enabled`) — 404,
как неизвестный адрес. Что сотрудник может в разделе — полномочия отметки, их проверяет модуль
(`modules/sales/api.py`): видит, но не вправе — 403 ERR-SALES-006. `SalesActor` строится
с действующими замещениями (`load_sales_actor`): заместитель действует «за» отсутствующего.

Отметку ставит и снимает менеджер отеля кнопками карточки сотрудника (`team_actions`), и себе;
суперадмину её не ставят. Экраны — `sales_views.py` и `sales_card.py`, страницы —
`sales_pages.py`, действия — `sales_api.py`. Надписи — запись founder-review PR этой задачи.
"""

from __future__ import annotations

from typing import Final

from fastapi import HTTPException, Request

from hospitality.modules.sales import api as sales_api
from hospitality.platform import staff_auth
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import MembershipStatus, StaffRole, UserStatus
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import TenantMemberView
from hospitality.shared.config import get_settings
from hospitality.staff_portal import queue
from hospitality.staff_portal.browser import require_json_same_origin, require_upload_same_origin

NAV_TITLE: Final = "Продажи"
SHEETS_NAV_TITLE: Final = "Листы для служб"
PAGE_SUB: Final = "Запросы клиентов отдела продаж и карточки клиентов"
# Учебный режим (spec 0100 §1): пока у почты, Opera и 1С стоят Fake-адаптеры — на каждом экране.
TRAINING_NOTICE: Final = (
    "Учебный режим: раздел пока не связан с почтой отдела, Opera и 1С. Письма клиентам "
    "отсюда не уходят, данных Opera и оплат здесь нет."
)
# Почта отдела настоящая (`MAILBOX_BACKEND=imap_smtp`, #1523): письма уходят клиентам.
TRAINING_NOTICE_LIVE_MAIL: Final = (
    "Учебный режим: раздел пока не связан с Opera и 1С — данных Opera и оплат здесь нет. "
    "Почта отдела настоящая: письма отсюда уходят клиентам."
)
# Отель принимает отчёты Opera (#1522): данные Opera в разделе есть, записи в неё — нет.
TRAINING_NOTICE_OPERA: Final = (
    "Учебный режим: раздел пока не связан с почтой отдела и 1С. Письма клиентам отсюда "
    "не уходят, оплат здесь нет. Данные Opera — из её последних отчётов."
)
TRAINING_NOTICE_OPERA_LIVE_MAIL: Final = (
    "Учебный режим: раздел пока не связан с 1С — оплат здесь нет. Почта отдела настоящая: "
    "письма отсюда уходят клиентам. Данные Opera — из её последних отчётов."
)

Department = sales_api.SalesDepartment
Level = sales_api.SalesLevel


def training_notice(config: TenantConfig) -> str:
    """Плашка учебного режима: по адаптеру почты процесса (app и worker — одно значение)
    и по тому, принимает ли отель отчёты Opera."""
    settings = get_settings()
    opera = settings.pms_backend == "opera_report" and config.pms_source == "opera_report"
    if settings.mailbox_backend == "fake":
        return TRAINING_NOTICE_OPERA if opera else TRAINING_NOTICE
    return TRAINING_NOTICE_OPERA_LIVE_MAIL if opera else TRAINING_NOTICE_LIVE_MAIL


DEPARTMENT_LABELS: Final = {Department.ROOMS: "Номера", Department.EVENTS: "Залы"}
STATUS_LABELS: Final = {
    sales_api.InquiryStatus.NEW: "Новый",
    sales_api.InquiryStatus.IN_WORK: "В работе",
    sales_api.InquiryStatus.WAITING_CLIENT: "Ждём клиента",
    sales_api.InquiryStatus.CONFIRMED: "Подтверждён",
    sales_api.InquiryStatus.CLOSED: "Закрыт",
    sales_api.InquiryStatus.LOST: "Отказ",
    sales_api.InquiryStatus.TRANSFERRED: "Передан в бронирование",
}
# Класс бейджа кабинета (styles.css) по статусу.
STATUS_BADGES: Final = {
    sales_api.InquiryStatus.NEW: "badge-new",
    sales_api.InquiryStatus.IN_WORK: "badge-in_progress",
    sales_api.InquiryStatus.WAITING_CLIENT: "badge-in_progress",
    sales_api.InquiryStatus.CONFIRMED: "badge-guest",
    sales_api.InquiryStatus.CLOSED: "",
    sales_api.InquiryStatus.LOST: "",
    sales_api.InquiryStatus.TRANSFERRED: "",
}
KIND_LABELS: Final = {
    sales_api.InquiryKind.GROUP: "Группа",
    sales_api.InquiryKind.BOOKING: "Бронь по договору",
    sales_api.InquiryKind.AGREEMENT: "Условия на период",
    sales_api.InquiryKind.EVENT: "Мероприятие",
}
SOURCE_LABELS: Final = {
    sales_api.InquirySource.PHONE: "Телефон",
    sales_api.InquirySource.WHATSAPP: "WhatsApp",
    sales_api.InquirySource.BOOKING_SITE: "Сайт бронирования",
    sales_api.InquirySource.MAIL: "Почта",
    sales_api.InquirySource.SITE: "Сайт отеля",
    sales_api.InquirySource.LINKEDIN: "LinkedIn",
    sales_api.InquirySource.NEWS: "Новости",
    sales_api.InquirySource.OTHER: "Другое",
}
CLIENT_KIND_LABELS: Final = {
    sales_api.ClientKind.COMPANY: "Компания",
    sales_api.ClientKind.AGENCY: "Агентство",
    sales_api.ClientKind.PRIVATE: "Частный",
}

# Отметка в «Сотрудниках» (spec 0098 §9): уровень по отделу, «смотрит», «бухгалтер».
TEAM_ACCESS: Final[dict[str, tuple[str, sales_api.SalesAccess]]] = {
    "rooms_member": (
        "Продажи: сотрудник отдела номеров",
        sales_api.SalesAccess(rooms=Level.MEMBER),
    ),
    "rooms_head": ("Продажи: руководитель отдела номеров", sales_api.SalesAccess(rooms=Level.HEAD)),
    "events_member": (
        "Продажи: сотрудник отдела залов",
        sales_api.SalesAccess(events=Level.MEMBER),
    ),
    "events_head": ("Продажи: руководитель отдела залов", sales_api.SalesAccess(events=Level.HEAD)),
    "viewer": ("Продажи: только смотреть", sales_api.SalesAccess(viewer=True)),
    "accountant": ("Продажи: бухгалтер", sales_api.SalesAccess(accountant=True)),
}
TEAM_REMOVE: Final = "Снять доступ к продажам"
TEAM_CONFIRM: Final = (
    "{name}: «{label}». Человек увидит запросы и клиентов отдела — контакты и переписку "
    "с клиентами. Ставьте только тем, кто работает с продажами."
)
TEAM_CONFIRM_REMOVE: Final = (
    "Снять доступ к продажам? {name} больше не увидит раздел «Продажи». Запросы, которые "
    "человек вёл, останутся отделу."
)

# Уровень раздела не открывает и не закрывает: любой уровень, дальше решает отметка.
_any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)


def section_on(config: TenantConfig | None) -> bool:
    """Раздел включён у отеля (`sales_enabled`, spec 0098 §2); отель без конфига — нет."""
    return config is not None and config.sales_enabled


def sheets_recipient(staff: StaffContext, config: TenantConfig | None) -> bool:
    """«Листы для служб» (spec 0098 §6): «Продажи» у отеля включены, и служба сотрудника —
    получатель листа заезда группы или это менеджер отеля. Отметка доступа не нужна."""
    if config is None or not section_on(config):
        return False
    if staff.role_key is StaffRole.MANAGER:
        return True
    return not staff.service_keys.isdisjoint(config.sales.group_sheet_services)


async def require_view(staff: StaffContext) -> TenantConfig:
    """Конфиг отеля, если раздел включён и у сотрудника есть отметка; иначе 404."""
    config = await queue.tenant_config(staff)
    if config is None or not section_on(config) or not staff.sales_access.has_any:
        raise HTTPException(status_code=404)
    return config


async def actor_of(staff: StaffContext) -> sales_api.SalesActor:
    """Кто действует в модуле — с замещениями на сегодня (spec 0108 §4)."""
    return await sales_api.load_sales_actor(staff)


async def action(request: Request) -> tuple[StaffContext, TenantConfig, sales_api.SalesActor]:
    """Действие раздела: CSRF-щит, любой уровень, отметка; полномочие проверяет модуль."""
    require_json_same_origin(request)
    return await _acting(request)


async def upload_action(
    request: Request,
) -> tuple[StaffContext, TenantConfig, sales_api.SalesActor]:
    """Загрузка файла раздела («Загрузить список» группы): CSRF-щит multipart, дальше — как
    `action`. Тело маршрут читает только после этой проверки (канон `platform/upload_form.py`)."""
    require_upload_same_origin(request)
    return await _acting(request)


async def _acting(request: Request) -> tuple[StaffContext, TenantConfig, sales_api.SalesActor]:
    staff = await _any_role(request)
    config = await require_view(staff)
    return staff, config, await actor_of(staff)


def money_departments(actor: sales_api.SalesActor) -> list[sales_api.SalesDepartment]:
    """Отделы вкладки «Деньги» (spec 0107 §5): ведёт отдел, видит его деньги (`finance`) или
    подтверждает в нём оплату. Пусто — вкладки нет."""
    return [
        department
        for department in sales_api.SalesDepartment
        if actor.can_view(department)
        and (
            sees_money(actor, department)
            or actor.can(sales_api.SalesPermission.CONFIRM_PAYMENT, department)
        )
    ]


def sees_money(actor: sales_api.SalesActor, department: sales_api.SalesDepartment) -> bool:
    """Строка денег запроса и «Задолженность» — `work` или `finance`, как модуль."""
    return actor.can_edit(department) or actor.can(sales_api.SalesPermission.FINANCE, department)


def access_key(access: sales_api.SalesAccess) -> str | None:
    """Кнопка «Сотрудников», которой соответствует отметка; поправки и два отдела — None."""
    return next((key for key, (_, value) in TEAM_ACCESS.items() if value == access), None)


def team_note(member: TenantMemberView, *, active: bool) -> str | None:
    """Пометка в «Сотрудниках»: какой доступ к продажам у человека."""
    access = member.sales_access
    if not active or not access.has_any:
        return None
    key = access_key(access)
    if key is not None:
        return TEAM_ACCESS[key][0]
    return "Продажи: " + ", ".join(access.marks())


def team_actions(member: TenantMemberView, *, section: bool) -> list[dict[str, str]]:
    """Кнопки менеджера у карточки (вызывающий уже отсёк суперадмина). Дать доступ —
    действующему и при включённом разделе; снять — всегда, и с отключённого."""
    active = (
        member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
    )
    current = access_key(member.sales_access)
    actions: list[dict[str, str]] = []
    if active and section:
        actions += [
            {
                "access": key,
                "label": label,
                "confirm": TEAM_CONFIRM.format(name=member.display_name, label=label),
            }
            for key, (label, _) in TEAM_ACCESS.items()
            if key != current
        ]
    if member.sales_access.has_any:
        actions.append(
            {
                "access": "",
                "label": TEAM_REMOVE,
                "confirm": TEAM_CONFIRM_REMOVE.format(name=member.display_name),
            }
        )
    return actions
