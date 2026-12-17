"""Итоги заявок, не ушедшие гостю, — для плашки в кабинете (spec 0102 §4.2, #1571).

Итог или поправка о возврате не ушли гостю (WhatsApp: молчит дольше суток, а шаблона нет,
или Meta отказала). Есть чат службы в Telegram — туда уходит «⚠️» (`telegram/guest_delivery.py`);
нет — доставка пишет строку сюда, а кабинет показывает её плашкой тем, кто видит заявку
в очереди (`staff_portal/guest_undelivered_api.py`), пока кто-то не нажмёт «Сообщили гостю».
Следующее уведомление по той же заявке, дошедшее до гостя, снимает её плашку: гость уже
знает, что с заявкой сейчас.

Причина одними словами в обоих местах (P-12) — `REASON_TEXTS`. Функции — свои транзакции
под RLS текущего тенанта (канон `store.py`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from hospitality.channels.common.guest_push import GuestNoticeKind, UndeliveredReason
from hospitality.channels.common.models import GuestUndeliveredNotice
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import current_tenant_id

# Почему не ушло — середина «⚠️» в чате службы и плашки в кабинете (founder-review
# 2026-12-16-pr1192-whatsapp): с маленькой буквы и без точки.
REASON_TEXTS: Final = {
    UndeliveredReason.NO_TEMPLATE: (
        "он не писал больше суток, а шаблона для такого сообщения у отеля нет"
    ),
    UndeliveredReason.CHANNEL_UNAVAILABLE: "канал сейчас не может его отправить",
}
CHANNEL_LABELS: Final = {"whatsapp": "WhatsApp"}

# Неотмеченных строк у отеля — единицы: потолок только страхует чтение на каждой странице.
_LIST_LIMIT: Final = 50


@dataclass(frozen=True)
class UndeliveredNotice:
    """Последний не ушедший гостю итог по заявке."""

    request_id: uuid.UUID
    channel: str
    kind: GuestNoticeKind
    reason: UndeliveredReason
    created_at: datetime


async def record_undelivered(
    request_id: uuid.UUID,
    channel: str,
    kind: GuestNoticeKind,
    reason: UndeliveredReason,
    *,
    key: str,
) -> bool:
    """Записать неушедший итог; False — уже записан (повтор события, P-8)."""
    async with session_scope() as session:
        inserted = await session.scalar(
            insert(GuestUndeliveredNotice)
            .values(
                id=uuid.uuid4(),
                tenant_id=current_tenant_id(),
                request_id=request_id,
                channel=channel,
                notice_kind=kind.value,
                reason=reason.value,
                idempotency_key=key,
                created_at=utc_now(),
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
            .returning(GuestUndeliveredNotice.id)
        )
    return inserted is not None


async def resolve_request(request_id: uuid.UUID) -> bool:
    """Снять плашки заявки; False — снимать нечего (уже сняли или их не было)."""
    async with session_scope() as session:
        resolved = await session.scalars(
            update(GuestUndeliveredNotice)
            .where(
                GuestUndeliveredNotice.request_id == request_id,
                GuestUndeliveredNotice.resolved_at.is_(None),
            )
            .values(resolved_at=utc_now())
            .returning(GuestUndeliveredNotice.id)
        )
        return bool(resolved.all())


async def list_unresolved() -> list[UndeliveredNotice]:
    """Неотмеченные — по одной на заявку, последний итог; новые сверху."""
    async with session_scope() as session:
        rows = await session.scalars(
            select(GuestUndeliveredNotice)
            .where(GuestUndeliveredNotice.resolved_at.is_(None))
            .order_by(GuestUndeliveredNotice.created_at.desc(), GuestUndeliveredNotice.id)
            .limit(_LIST_LIMIT)
        )
        latest: dict[uuid.UUID, UndeliveredNotice] = {}
        for row in rows:
            latest.setdefault(
                row.request_id,
                UndeliveredNotice(
                    request_id=row.request_id,
                    channel=row.channel,
                    kind=GuestNoticeKind(row.notice_kind),
                    reason=UndeliveredReason(row.reason),
                    created_at=row.created_at,
                ),
            )
    return list(latest.values())
