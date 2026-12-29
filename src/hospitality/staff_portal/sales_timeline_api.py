"""JSON-действия «Истории» карточки и объединения дублей «Продаж» (spec 0098 §7, Н-4, #1602);
зовёт `static/sales.js`.

Канон — `sales_api.py`: CSRF-щит и отметка (`sales.action`), тело — схема модуля или своя
(`extra="forbid"`). Полномочие проверяет модуль: «Записать» и «Объединить с…» — `work` в отделе
запроса (иначе 403 ERR-SALES-006), клиентов с разными БИН/ИИН — руководитель (006);
объединить нельзя — 409 ERR-SALES-010; чужое или нет такого номера — 404 ERR-SALES-001.
Ответ — `{"ok": true}`.
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.sales import api as sales_api
from hospitality.staff_portal import sales

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])

_OK: Final = {"ok": True}


class MergeBody(BaseModel):
    """«Объединить с…»: номер второго запроса — «П-{n}» без буквы."""

    model_config = ConfigDict(extra="forbid")

    number: int = Field(ge=1)


class ClientMergeBody(BaseModel):
    """«Объединить клиентов»: вторая карточка — её всё перейдёт к этой."""

    model_config = ConfigDict(extra="forbid")

    client_id: uuid.UUID


@router.post(
    "/sales/inquiries/{inquiry_id}/notes",
    summary="Продажи: записать звонок, встречу или показ (spec 0098 §7)",
)
async def record_sales_note(
    request: Request, inquiry_id: uuid.UUID, body: sales_api.NoteCreate
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.record_note(actor, inquiry_id, body)
    return _OK


@router.post(
    "/sales/inquiries/{inquiry_id}/merge",
    summary="Продажи: объединить с запросом по номеру — тот закроется «Дубль» (spec 0098 §7)",
)
async def merge_sales_inquiry(
    request: Request, inquiry_id: uuid.UUID, body: MergeBody
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    other = await sales_api.find_inquiry_id(actor, body.number)
    await sales_api.merge_inquiries(actor, inquiry_id, other)
    return _OK


@router.post(
    "/sales/clients/{client_id}/merge",
    summary="Продажи: объединить клиентов — вторая карточка уходит в эту (spec 0098 §7)",
)
async def merge_sales_client(
    request: Request, client_id: uuid.UUID, body: ClientMergeBody
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.merge_clients(actor, client_id, body.client_id)
    return _OK
