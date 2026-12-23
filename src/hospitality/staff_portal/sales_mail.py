"""«Переписка» в кабинете (spec 0098 §7, spec 0100 §3; #1516): раздел карточки запроса, вкладка
«Входящие без запроса» и скачивание вложения.

Данные — только через `modules/sales/api.py`; здесь — строки экрана по-русски. Переписку видит
тот, кто ведёт запросы отдела (`work`): у «смотрит» и бухгалтера раздела в карточке нет и вкладки
«Входящие» тоже (spec 0108 §3). Вложение файлом — полномочие `export_pd` (руководитель отдела
или добавленное): модуль пишет строку журнала выгрузок. Действия — `sales_mail_api.py`.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.files import file_response
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.staff_portal import pages, sales
from hospitality.staff_portal.sales_views import (
    TAB_INBOX,
    base_path,
    member_names,
    moment,
    page_context,
)

router = APIRouter(tags=["staff-portal"])

NO_MAILBOX: Final = (
    "Ящик отдела не подключён: письма клиентов сюда не приходят, отправить отсюда нельзя."
)
SILENT: Final = "Почта не читается с {since} — проверяйте ящик сами."
NO_LETTERS: Final = "Писем по запросу пока нет."
EMPTY_INBOX: Final = "Новых писем без запроса нет."
SEND_HINT: Final = "Ответ уйдёт с адреса {address} в цепочку последнего письма клиента."
FIRST_REPLY: Final = "Первый ответ клиенту: {moment}"
ANONYMIZED: Final = "Письмо обезличено."
OWN_SENDER: Final = "Отдел"
INBOX: Final = "«Входящие»"
MOVED: Final = "Перенесено: {who}, {moment} — из {source} в {target}"
DELIVERY: Final = {
    sales_api.DeliveryState.QUEUED: "Отправляется…",
    sales_api.DeliveryState.SENT: "Отправлено {moment}",
    sales_api.DeliveryState.FAILED: "Не отправлено: почта отдела не приняла письмо.",
    sales_api.DeliveryState.UNKNOWN: "Письмо могло уйти. Проверьте отправленные.",
}
ATTACHMENT_NOTES: Final = {
    sales_api.AttachmentState.REJECTED: "вложение отклонено",
    sales_api.AttachmentState.DELETED: "удалено по сроку хранения",
}


def _label(number: int | None) -> str:
    return f"П-{number}" if number is not None else INBOX


def _letter(
    read: sales_api.MessageRead,
    config: TenantConfig,
    *,
    files_base: str,
    can_download: bool,
    editable: bool,
) -> dict[str, Any]:
    incoming = read.direction is sales_api.MessageDirection.IN
    delivery = ""
    if read.delivery is not None:
        when = moment(read.delivered_at or read.occurred_at, config)
        delivery = DELIVERY[read.delivery].format(moment=when)
    retryable = {sales_api.DeliveryState.FAILED, sales_api.DeliveryState.UNKNOWN}
    return {
        "id": str(read.id),
        "incoming": incoming,
        "sender": read.from_address or OWN_SENDER,
        "to": ", ".join(read.to_addresses),
        "cc": ", ".join(read.cc_addresses),
        "when": moment(read.occurred_at, config),
        "subject": read.subject or "",
        "text": read.text or "",
        "anonymized": ANONYMIZED if read.anonymized else "",
        "attachments": [
            {
                "name": item.name or "вложение",
                "href": f"{files_base}/{read.id}/files/{item.file_id}"
                if can_download and item.file_id
                else "",
                "note": ATTACHMENT_NOTES.get(item.state, ""),
            }
            for item in read.attachments
        ],
        "delivery": delivery,
        "failed": read.delivery in retryable and editable and not read.anonymized,
        "unknown": read.delivery is sales_api.DeliveryState.UNKNOWN and editable,
        "movable": incoming and editable and not read.anonymized,
    }


async def mail_context(
    staff: StaffContext,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    inquiry: sales_api.InquiryRead,
) -> dict[str, Any]:
    """Раздел «Переписка» карточки; без `work` в отделе запроса — раздела нет."""
    if not actor.can(sales_api.SalesPermission.WORK, inquiry.department):
        return {"mail": None}
    feed = await sales_api.inquiry_mail(actor, inquiry.id)
    names = await member_names(staff)
    files_base = f"{base_path(staff)}/mail"
    can_download = actor.can(sales_api.SalesPermission.EXPORT_PD, inquiry.department)
    box = feed.mailbox
    last = next((m for m in reversed(feed.messages) if m.from_address and not m.anonymized), None)
    subject = (last.subject or "") if last is not None else ""
    if subject and not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    return {
        "mail": {
            "letters": [
                _letter(
                    read,
                    config,
                    files_base=files_base,
                    can_download=can_download,
                    editable=inquiry.editable,
                )
                for read in feed.messages
            ],
            "moves": [
                MOVED.format(
                    who=names.get(move.by_user_id, "сотрудник"),
                    moment=moment(move.created_at, config),
                    source=_label(move.from_number),
                    target=_label(move.to_number),
                )
                for move in feed.moves
            ],
            "empty": NO_LETTERS,
            "no_mailbox": NO_MAILBOX if box is None else "",
            "silent": SILENT.format(since=moment(box.silent_since, config))
            if box is not None and box.silent_since is not None
            else "",
            # Обезличенная лента нового письма не примет (002, `require_live_feed`).
            "can_send": box is not None and inquiry.editable and inquiry.anonymized_at is None,
            "reply_to": last.from_address if last is not None else "",
            "reply_subject": subject,
            "send_hint": SEND_HINT.format(address=box.address) if box is not None else "",
            "first_reply": FIRST_REPLY.format(moment=moment(feed.first_reply_at, config))
            if feed.first_reply_at is not None
            else "",
            "can_phone": feed.first_reply_at is None and inquiry.editable,
        }
    }


@router.get(
    "/{tenant_slug}/sales/inbox",
    response_class=HTMLResponse,
    summary="«Продажи»: «Входящие без запроса» — письма, которые не легли в запрос (spec 0098 §7)",
)
async def sales_inbox_page(request: Request, tenant_slug: str) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    actor = await sales.actor_of(result)
    if not actor.works_anywhere:
        raise HTTPException(status_code=404)
    letters = await sales_api.list_inbox(actor)
    statuses = await sales_api.mailbox_statuses(actor)
    files_base = f"{base_path(result)}/mail"
    context = page_context(result, actor, config, TAB_INBOX)
    context.update(
        inbox=[
            _letter(
                read,
                config,
                files_base=files_base,
                can_download=actor.can(sales_api.SalesPermission.EXPORT_PD, read.department),
                editable=True,
            )
            for read in letters
        ],
        inbox_empty=EMPTY_INBOX,
        inbox_notices=[
            SILENT.format(since=moment(status.silent_since, config))
            for status in statuses
            if status.silent_since is not None
        ]
        or ([] if statuses else [NO_MAILBOX]),
    )
    return await pages.hotel_page(result, "sales.html", **context)


@router.get(
    "/{tenant_slug}/sales/mail/{message_id}/files/{file_id}",
    summary="«Продажи»: вложение письма файлом — `export_pd`, строка журнала выгрузок",
)
async def sales_mail_file(
    request: Request, tenant_slug: str, message_id: uuid.UUID, file_id: uuid.UUID
) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    await sales.require_view(result)
    actor = await sales.actor_of(result)
    try:
        stored = await sales_api.download_attachment(actor, message_id, file_id)
    except AppError as exc:
        if exc.code in {sales_api.ERR_SALES_NOT_FOUND, sales_api.ERR_SALES_FORBIDDEN}:
            raise HTTPException(status_code=404) from exc
        raise
    return file_response(stored)
