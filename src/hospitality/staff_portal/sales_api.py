"""JSON-действия раздела «Продажи» (spec 0098 §4–§7, #1513); зовёт `static/sales.js`.

Канон — `timesheet_api.py`: CSRF-щит и отметка на каждом действии (`sales.action`), тело —
схема границы модуля (`extra="forbid"`): лишнее поле или кривая дата — 422 ERR-PLATFORM-002
до модуля. Полномочие проверяет модуль (`modules/sales/api.py`): видит, но не вправе — 403
ERR-SALES-006, нет или чужое — 404 ERR-SALES-001, переход устарел — 409 ERR-SALES-002. Ответ —
`{"ok": true}` или адрес новой карточки. Тут же — кнопки менеджера отеля «Продажи: …» в
«Сотрудниках»: действие отметки доступа, а `team_api.py` и так длинный.
Журнал действий пишет модуль — с «за кого» у заместителя (spec 0108 §4).
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.sales import api as sales_api
from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_sales_access import set_member_sales_access
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import queue, sales
from hospitality.staff_portal.browser import require_json_same_origin

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])
logger = get_logger(module=__name__)

_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)
_OK: Final = {"ok": True}


class ManagerBody(BaseModel):
    """«Взять себе», «Передать…» (с запиской преемнику) или None — в «Без ответственного»."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    manager_user_id: uuid.UUID | None
    note: str | None = Field(default=None, max_length=1000)


class SalesAccessBody(BaseModel):
    """Кнопка «Сотрудников»: ключ `sales.TEAM_ACCESS` или пусто — снять."""

    model_config = ConfigDict(extra="forbid")

    access: str = Field(max_length=32)


def _base(tenant_slug: str) -> str:
    return f"/staff/{tenant_slug}/sales"


@router.post("/sales/inquiries", summary="Продажи: добавить запрос рукой (spec 0098 §7)")
async def add_sales_inquiry(
    request: Request, tenant_slug: str, body: sales_api.InquiryCreate
) -> dict[str, str]:
    """Телефон, мессенджер, сайт бронирования: строку витрины форма не ставит. Принявший
    запрос рукой его и ведёт; группу модуль сам отдаёт менеджеру по группам (spec 0098 §4)."""
    _, _, actor = await sales.action(request)
    created = await sales_api.create_inquiry(
        actor, body.model_copy(update={"showroom_request_id": None})
    )
    if created.manager_user_id is None:
        # Запрос уже записан: сбой «Взять себе» (409 параллельного нажатия, обрыв связи) не
        # должен вернуть форме ошибку — повторная отправка завела бы второй «П-…». Карточка
        # остаётся в «Без ответственного», её адрес — в ответе.
        try:
            await sales_api.take_inquiry(actor, created.id)
        except Exception as error:
            logger.warning(
                "sales.inquiry_take_after_create_failed",
                inquiry_id=str(created.id),
                error_code=error.code if isinstance(error, AppError) else None,
                exc_info=not isinstance(error, AppError),
            )
    return {"id": str(created.id), "href": f"{_base(tenant_slug)}/inquiries/{created.id}"}


@router.post("/sales/inquiries/{inquiry_id}", summary="Продажи: изменить шапку запроса")
async def update_sales_inquiry(
    request: Request, inquiry_id: uuid.UUID, body: sales_api.InquiryUpdate
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.update_inquiry(actor, inquiry_id, body)
    return _OK


@router.post("/sales/inquiries/{inquiry_id}/status", summary="Продажи: сменить статус запроса")
async def change_sales_inquiry_status(
    request: Request, inquiry_id: uuid.UUID, body: sales_api.StatusChange
) -> dict[str, bool]:
    """«Передан в бронирование» сюда не попадёт: переход ставит только `transfer` (002)."""
    _, _, actor = await sales.action(request)
    await sales_api.change_inquiry_status(actor, inquiry_id, body)
    return _OK


@router.post("/sales/inquiries/{inquiry_id}/milestones", summary="Продажи: отметить шаг")
async def mark_sales_milestone(
    request: Request, inquiry_id: uuid.UUID, body: sales_api.MilestoneMark
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.mark_milestone(actor, inquiry_id, body)
    return _OK


@router.post(
    "/sales/inquiries/{inquiry_id}/milestones/{key}/unmark", summary="Продажи: снять отметку шага"
)
async def unmark_sales_milestone(
    request: Request, inquiry_id: uuid.UUID, key: sales_api.MilestoneKey
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.unmark_milestone(actor, inquiry_id, key)
    return _OK


@router.post("/sales/inquiries/{inquiry_id}/take", summary="Продажи: взять запрос себе")
async def take_sales_inquiry(request: Request, inquiry_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.take_inquiry(actor, inquiry_id)
    return _OK


@router.post(
    "/sales/inquiries/{inquiry_id}/manager",
    summary="Продажи: передать другому или в «Без ответственного»",
)
async def set_sales_inquiry_manager(
    request: Request, inquiry_id: uuid.UUID, body: ManagerBody
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.assign_inquiry_manager(
        actor, inquiry_id, body.manager_user_id, note=body.note or None
    )
    return _OK


@router.post(
    "/sales/inquiries/{inquiry_id}/transfer", summary="Продажи: передать в отдел бронирования"
)
async def transfer_sales_inquiry(request: Request, inquiry_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.transfer_to_booking(actor, inquiry_id)
    return _OK


@router.post("/sales/inquiries/{inquiry_id}/keep", summary="Продажи: оставить в отделе продаж")
async def keep_sales_inquiry(request: Request, inquiry_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.keep_in_sales(actor, inquiry_id)
    return _OK


@router.post("/sales/clients", summary="Продажи: добавить клиента")
async def add_sales_client(
    request: Request, tenant_slug: str, body: sales_api.ClientCreate
) -> dict[str, str]:
    _, _, actor = await sales.action(request)
    created = await sales_api.create_client(actor, body)
    return {"id": str(created.id), "href": f"{_base(tenant_slug)}/clients/{created.id}"}


@router.post("/sales/clients/{client_id}", summary="Продажи: изменить клиента и «Что помнить»")
async def update_sales_client(
    request: Request, client_id: uuid.UUID, body: sales_api.ClientUpdate
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.update_client(actor, client_id, body)
    return _OK


@router.post("/sales/clients/{client_id}/contacts", summary="Продажи: добавить контакт клиента")
async def add_sales_contact(
    request: Request, client_id: uuid.UUID, body: sales_api.ContactInput
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.add_contact(actor, client_id, body)
    return _OK


@router.post(
    "/sales/clients/{client_id}/agreements", summary="Продажи: добавить условия договора клиента"
)
async def add_sales_agreement(
    request: Request, client_id: uuid.UUID, body: sales_api.AgreementInput
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.add_agreement(actor, client_id, body)
    return _OK


@router.post(
    "/team/members/{user_id}/sales-access",
    summary="Менеджер отеля: дать или снять доступ к «Продажам» (spec 0098 §9)",
)
async def set_team_member_sales_access(
    request: Request, user_id: uuid.UUID, body: SalesAccessBody
) -> dict[str, bool]:
    """Менеджер отеля ставит отметку целиком одной кнопкой; пусто — снять. Раздел выключен —
    дать нельзя (404), снять можно. Суперадмину — ERR-AUTH-013, чужому — ERR-AUTH-008."""
    require_json_same_origin(request)
    context = await _manager_role(request)
    if body.access:
        if body.access not in sales.TEAM_ACCESS:
            raise AppError(
                code=VALIDATION_ERROR_CODE,
                message="Unknown sales access preset",
                status_code=422,
            )
        if not sales.section_on(await queue.tenant_config(context)):
            raise HTTPException(status_code=404)
        access = sales.TEAM_ACCESS[body.access][1]
    else:
        access = sales_api.SalesAccess()
    await set_member_sales_access(user_id, context.tenant_id, access, actor_user_id=context.user_id)
    return _OK
