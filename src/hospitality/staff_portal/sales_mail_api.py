"""JSON-действия «Переписки» (spec 0098 §7, spec 0100 §3; #1516); зовёт `static/sales.js`.

Канон — `sales_api.py`: CSRF-щит и отметка на каждом действии (`sales.action`), полномочие —
в модуле (видит, но не вправе — 403 ERR-SALES-006, нет или чужое — 404 ERR-SALES-001, переход
устарел — 409 ERR-SALES-002). «Отправить» кладёт письмо в очередь (outbox): исход виден в ленте
после перезагрузки. «Кому» и «Копия» — адреса через запятую, точку с запятой или пробел.
"""

from __future__ import annotations

import re
import uuid
from typing import Final

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hospitality.modules.sales import api as sales_api
from hospitality.shared.ports.mailbox import normalize_address
from hospitality.staff_portal import sales

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])

_OK: Final = {"ok": True}
_SEPARATORS: Final = re.compile(r"[,;\s]+")


class MailForm(BaseModel):
    """Форма «Написать письмо»: адреса строкой, как их вписывает менеджер; кривой адрес —
    422 до модуля."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    to: list[str] = Field(min_length=1, max_length=sales_api.MAX_RECIPIENTS)
    cc: list[str] = Field(default_factory=list, max_length=sales_api.MAX_RECIPIENTS)
    subject: str = Field(min_length=1, max_length=1000)
    text: str = Field(min_length=1, max_length=sales_api.MAX_DRAFT_TEXT)

    @field_validator("to", "cc", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, str):
            return [normalize_address(item) for item in _SEPARATORS.split(value) if item]
        return value

    def draft(self) -> sales_api.MailDraft:
        return sales_api.MailDraft(to=self.to, cc=self.cc, subject=self.subject, text=self.text)


class MoveBody(BaseModel):
    """«К запросу…» и «Перенести в запрос…»: номер «П-{n}»; None — обратно во «Входящие»."""

    model_config = ConfigDict(extra="forbid")

    number: int | None = Field(default=None, ge=1)


def _card(tenant_slug: str, inquiry_id: uuid.UUID) -> str:
    return f"/staff/{tenant_slug}/sales/inquiries/{inquiry_id}"


@router.post(
    "/sales/inquiries/{inquiry_id}/mail",
    summary="Продажи: отправить письмо из карточки (spec 0100 §3)",
)
async def send_sales_mail(
    request: Request, tenant_slug: str, inquiry_id: uuid.UUID, body: MailForm
) -> dict[str, bool]:
    del tenant_slug
    _, _, actor = await sales.action(request)
    await sales_api.send_mail(actor, inquiry_id, body.draft())
    return _OK


@router.post(
    "/sales/inquiries/{inquiry_id}/phone-reply",
    summary="Продажи: «Ответил по телефону» — первый ответ без письма (spec 0098 §7)",
)
async def reply_sales_by_phone(
    request: Request, tenant_slug: str, inquiry_id: uuid.UUID
) -> dict[str, bool]:
    del tenant_slug
    _, _, actor = await sales.action(request)
    await sales_api.mark_replied_by_phone(actor, inquiry_id)
    return _OK


@router.post(
    "/sales/mail/{message_id}/retry",
    summary="Продажи: «Отправить снова» — письмо не ушло или исход неизвестен",
)
async def retry_sales_mail(
    request: Request, tenant_slug: str, message_id: uuid.UUID
) -> dict[str, bool]:
    del tenant_slug
    _, _, actor = await sales.action(request)
    await sales_api.retry_mail(actor, message_id)
    return _OK


@router.post(
    "/sales/mail/{message_id}/sent",
    summary="Продажи: «Оно ушло» — менеджер нашёл письмо в «Отправленных»",
)
async def confirm_sales_mail(
    request: Request, tenant_slug: str, message_id: uuid.UUID
) -> dict[str, bool]:
    del tenant_slug
    _, _, actor = await sales.action(request)
    await sales_api.confirm_mail_sent(actor, message_id)
    return _OK


@router.post(
    "/sales/mail/{message_id}/inquiry",
    summary="Продажи: «Создать запрос» из письма «Входящих» (spec 0098 §7)",
)
async def create_sales_inquiry_from_mail(
    request: Request, tenant_slug: str, message_id: uuid.UUID
) -> dict[str, str]:
    _, _, actor = await sales.action(request)
    read = await sales_api.create_inquiry_from_message(actor, message_id, sales_api.InboxInquiry())
    assert read.inquiry_id is not None  # письмо только что легло в новый запрос
    return {"href": _card(tenant_slug, read.inquiry_id)}


@router.post(
    "/sales/mail/{message_id}/move",
    summary="Продажи: «К запросу…» и «Перенести в запрос…» по номеру (spec 0098 §7)",
)
async def move_sales_mail(
    request: Request, tenant_slug: str, message_id: uuid.UUID, body: MoveBody
) -> dict[str, bool]:
    del tenant_slug
    _, _, actor = await sales.action(request)
    target = None
    if body.number is not None:
        target = await sales_api.find_inquiry_id(actor, body.number)
    await sales_api.move_message(actor, message_id, target)
    return _OK


@router.post(
    "/sales/mail/{message_id}/dismiss",
    summary="Продажи: «Не запрос» — письмо уходит из «Входящих» (spec 0098 §7)",
)
async def dismiss_sales_mail(
    request: Request, tenant_slug: str, message_id: uuid.UUID
) -> dict[str, bool]:
    del tenant_slug
    _, _, actor = await sales.action(request)
    await sales_api.dismiss_message(actor, message_id)
    return _OK
