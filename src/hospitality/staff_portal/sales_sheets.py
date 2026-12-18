"""«Листы для служб» (spec 0098 §6, #1515): листы заезда групп для служб-получателей,
кнопка «Принято» и пуш о новой версии.

Страницу видит сотрудник любого уровня, чья служба среди получателей листа в настройке
отдела (`SalesConfig.group_sheet_services`), и менеджер отеля — все листы; отметка доступа
к «Продажам» не нужна. Раздел «Продажи» у отеля выключен или служба не получатель — 404, как
неизвестный адрес. Список гостей — только ресепшену и менеджеру отеля (решает модуль),
остальным — числа. «Принято» ставится за все службы сотрудника среди получателей версии;
прежняя версия — 409 ERR-SALES-002, чужой лист — 404 ERR-SALES-001.

Пуш — канон `memos_push.py`: лист уже записан, сбой службы пуша его не отменяет — WARNING,
а лист виден на странице. Текст без названия группы и имён: пуш видно на заблокированном
экране. Одна метка на группу: новая версия заменяет прежнее уведомление.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import MembershipStatus, StaffRole, UserStatus
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_push import PushMessage, StaffPushSubscription, deliver
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.db import session_scope
from hospitality.shared.humanize import month_day_ru
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.web_push import PushOutcome, web_push_or_none
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_selection, pages, queue, sales, sales_group
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.sales_views import hotel_today, member_names, moment

logger = get_logger(module=__name__)

router = APIRouter(tags=["staff-portal"])

NAV_TITLE: Final = sales.SHEETS_NAV_TITLE
PAGE_SUB: Final = "Мероприятия и группы, к которым готовится ваша служба"
EMPTY: Final = "Листов на ближайшие даты нет."
NEW_SHEET: Final = "Новый лист"
CHANGE: Final = "Изменение: {text}"
PUSH_TITLE: Final = NAV_TITLE
PUSH_NEW: Final = "Лист заезда группы на {date}"
PUSH_CHANGED: Final = "Изменение в листе заезда группы на {date}"
# Сутки: телефон, выключенный на ночь, получит уведомление утром (как у записок).
PUSH_TTL_SECONDS: Final = 86_400


async def _require(staff: StaffContext) -> TenantConfig:
    config = await queue.tenant_config(staff)
    if config is None or not sales.sheets_recipient(staff, config):
        raise HTTPException(status_code=404)
    return config


def _sheet(
    item: sales_api.ServiceSheet,
    config: TenantConfig,
    names: dict[uuid.UUID, str],
    services: dict[str, str],
) -> dict[str, Any]:
    sheet = item.sheet
    acked = {ack.service_key for ack in sheet.acks}
    mine_open = [key for key in item.my_services if key not in acked]
    return {
        "id": str(sheet.id),
        "title": f"П-{sheet.number} · {sales_group.SHEET_TITLE} · версия {sheet.version}",
        "sent": moment(sheet.sent_at, config),
        "new": sheet.version == 1 and bool(mine_open),
        "changes": [CHANGE.format(text=line) for line in sheet.changes],
        "lines": sales_group.sheet_lines(sheet, names),
        "acks": sales_group.acks(sheet, config, services),
        "can_ack": bool(mine_open),
        "guests": [
            {
                "person": f"{row.last_name} {row.first_name or ''}".strip(),
                "room_type": row.room_type or "",
                "dates": f"{row.check_in:%d.%m}–{row.check_out:%d.%m}"
                if row.check_in and row.check_out
                else "",
                "roommate": row.roommate or "",
                "note": row.note or "",
            }
            for row in item.guests_list
        ]
        if item.guests_list is not None
        else None,
    }


@router.get(
    "/{tenant_slug}/sales-sheets",
    response_class=HTMLResponse,
    summary="«Листы для служб»: листы заезда групп и «Принято» (spec 0098 §6)",
)
async def sales_sheets_page(request: Request, tenant_slug: str) -> Response:
    """Служба не получатель листа или «Продажи» выключены — 404."""
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await _require(result)
    items = await sales_api.service_sheets(
        result.service_keys,
        sees_all=result.role_key is StaffRole.MANAGER,
        today=hotel_today(config),
    )
    names = await member_names(result)
    services = await memos_selection.service_names()
    return await pages.hotel_page(
        result,
        "sales_sheets.html",
        page_title=NAV_TITLE,
        page_sub=PAGE_SUB,
        tenant_name=result.tenant_name,
        actions_endpoint=f"/staff/{result.tenant_slug}/api/sales-sheets",
        empty=EMPTY,
        new_label=NEW_SHEET,
        sheets=[_sheet(item, config, names, services) for item in items],
    )


@router.post(
    "/{tenant_slug}/api/sales-sheets/{sheet_id}/ack",
    summary="«Листы для служб»: «Принято» за службы сотрудника (spec 0098 §6)",
)
async def ack_sales_sheet(request: Request, sheet_id: uuid.UUID) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await pages.any_role(request)
    await _require(staff)
    await sales_api.ack_sheet(staff.user_id, staff.service_keys, sheet_id)
    return {"ok": True}


async def notify_sheet(staff: StaffContext, sheet: sales_api.SheetRead) -> int:
    """Пуш службам-получателям новой версии листа; число доставленных. Пуша на контуре
    нет — молча ничего: лист виден на странице «Листы для служб»."""
    if web_push_or_none() is None:
        return 0
    try:
        return await _send(staff, sheet)
    except Exception:
        logger.warning("sales.sheet_push_failed", sheet_id=str(sheet.id), exc_info=True)
        return 0


async def _recipients(tenant_id: uuid.UUID, services: list[str]) -> set[uuid.UUID]:
    return {
        member.user_id
        for member in await list_tenant_members(tenant_id)
        if member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
        and not member.is_platform_admin
        and not set(member.service_keys).isdisjoint(services)
    }


async def _send(staff: StaffContext, sheet: sales_api.SheetRead) -> int:
    users = await _recipients(staff.tenant_id, sheet.services)
    if not users:
        return 0
    text = PUSH_NEW if sheet.version == 1 else PUSH_CHANGED
    message = PushMessage(
        title=PUSH_TITLE,
        body=text.format(date=month_day_ru(sheet.arrival_date)),
        url=f"/staff/{staff.tenant_slug}/sales-sheets",
        tag=f"sales-sheet-{sheet.inquiry_id}",
    )
    with tenant_context(staff.tenant_id):
        async with session_scope() as session:
            subscriptions = list(
                await session.scalars(
                    select(StaffPushSubscription).where(StaffPushSubscription.user_id.in_(users))
                )
            )
        delivered = 0
        for subscription in subscriptions:
            delivery = await deliver(subscription, message, ttl_seconds=PUSH_TTL_SECONDS)
            delivered += delivery.outcome is PushOutcome.DELIVERED
    logger.info(
        "sales.sheet_push_sent",
        sheet_id=str(sheet.id),
        recipients=len(users),
        subscriptions=len(subscriptions),
        delivered=delivered,
    )
    return delivered
