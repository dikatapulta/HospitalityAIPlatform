"""Плашка «Гостю не ушло сообщение» на каждой странице отеля (spec 0102 §4.2, #1571).

Итог заявки не ушёл гостю в WhatsApp, а чата службы в Telegram у отеля нет — строку пишет
доставка (`channels/common/undelivered.py`). Плашку строит `pages.hotel_page` через
`notice_context`, рисует `layout.html`, кнопку — `static/guest_undelivered.js`. Видит её тот,
кто видит заявку в очереди (`scope`, spec 0045 §5): служба заявки, ресепшен, менеджер — как
«⚠️» в чате службы. «Сообщили гостю» снимает плашку у всех. Канон JSON-действий —
`queue_api.py`: CSRF-щит, `require_role` любого уровня; граница службы — та же, что у плашки.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from fastapi import APIRouter, Request

from hospitality.channels.common import undelivered
from hospitality.channels.common.guest_push import GuestNoticeKind
from hospitality.modules.requests import api as requests_api
from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import scope
from hospitality.staff_portal.browser import require_json_same_origin

logger = get_logger(module=__name__)

router = APIRouter(prefix="/{tenant_slug}/api/guest-undelivered", tags=["staff-portal"])

_any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)

# Тексты сотруднику (запись founder-review PR #1635); причина — те же слова, что у «⚠️».
NOTICE_TEXT: Final = (
    "Гостю {room} не ушло сообщение в {channel}: заявка{number} «{summary}» {state}. "
    "{reason}. Сообщите гостю иначе — например, позвоните в номер."
)
STATE_TEXTS: Final = {
    GuestNoticeKind.REQUEST_DONE: "выполнена",
    GuestNoticeKind.REQUEST_DONE_PARTIAL: "выполнена частично",
    GuestNoticeKind.REQUEST_CANCELLED: "отменена",
    GuestNoticeKind.REQUEST_REOPENED: "снова в работе",
}
# Плашка верна, пока заявка в том состоянии, о котором гостю не ушло: выполненную вернули
# в работу — «выполнена» звонком гостю стало бы неправдой, плашка прячется до нового итога.
_STATUSES: Final = {
    GuestNoticeKind.REQUEST_DONE: {requests_api.RequestStatus.DONE},
    GuestNoticeKind.REQUEST_DONE_PARTIAL: {requests_api.RequestStatus.DONE},
    GuestNoticeKind.REQUEST_CANCELLED: {requests_api.RequestStatus.CANCELLED},
    GuestNoticeKind.REQUEST_REOPENED: {
        requests_api.RequestStatus.NEW,
        requests_api.RequestStatus.IN_PROGRESS,
    },
}
RESOLVE_LABEL: Final = "Сообщили гостю"
FAILED_TEXT: Final = "Не получилось. Попробуйте ещё раз."


def notice_text(
    notice: undelivered.UndeliveredNotice, request: requests_api.ServiceRequestRead
) -> str:
    reason = undelivered.REASON_TEXTS[notice.reason]
    return NOTICE_TEXT.format(
        room=f"комн. {request.room_number}" if request.room_number else "(комната не указана)",
        channel=undelivered.CHANNEL_LABELS.get(notice.channel, notice.channel),
        number=f" #{request.daily_number}" if request.daily_number is not None else "",
        summary=request.summary,
        state=STATE_TEXTS[notice.kind],
        reason=reason[:1].upper() + reason[1:],
    )


async def _visible(
    staff: StaffContext, request_ids: list[uuid.UUID]
) -> dict[uuid.UUID, requests_api.ServiceRequestRead]:
    """Заявки из списка, которые сотрудник видит в очереди (служба — spec 0045 §5)."""
    allowed = await scope.load_allowed_category_ids(staff)
    return {
        request.id: request
        for request in await requests_api.list_requests_by_ids(request_ids)
        if allowed is None or request.category_id in allowed
    }


async def notice_context(staff: StaffContext) -> dict[str, Any] | None:
    """Плашки неотмеченных итогов; None — показывать нечего (обычный случай — один запрос)."""
    notices = await undelivered.list_unresolved()
    if not notices:
        return None
    visible = await _visible(staff, [notice.request_id for notice in notices])
    api = f"/staff/{staff.tenant_slug}/api/guest-undelivered"
    items = [
        {
            "text": notice_text(notice, visible[notice.request_id]),
            "resolve_url": f"{api}/{notice.request_id}/resolve",
        }
        for notice in notices
        if notice.request_id in visible
        and visible[notice.request_id].status in _STATUSES[notice.kind]
    ]
    if not items:
        return None
    return {"resolve_label": RESOLVE_LABEL, "failed_text": FAILED_TEXT, "items": items}


@router.post("/{request_id}/resolve", summary="«Сообщили гостю»: плашка снята")
async def resolve(request: Request, request_id: uuid.UUID) -> dict[str, bool]:
    """`ok: false` — снимать нечего: уже сняли, плашки нет или заявка не его службы."""
    require_json_same_origin(request)
    staff = await _any_role(request)
    resolved = request_id in await _visible(staff, [request_id]) and (
        await undelivered.resolve_request(request_id)
    )
    logger.info(
        "staff.guest_undelivered_resolved",
        user_id=str(staff.user_id),
        request_id=str(request_id),
        resolved=resolved,
    )
    return {"ok": resolved}
