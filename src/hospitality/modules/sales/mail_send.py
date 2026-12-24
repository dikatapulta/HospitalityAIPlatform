"""Отправка письма из карточки запроса (spec 0098 §7, spec 0100 §3) и первый ответ.

«Отправить» пишет исходящее в ленту с исходом `queued` и событие `SalesMailQueued` одной
транзакцией; письмо уходит подписчиком воркера через outbox (ADR-016): порт зовётся вне
транзакции, исход пишет своя короткая. Ключ повтора — id строки: `Message-ID` письма
собран из него, и повтор доставки события второго письма не шлёт (P-8).

Исходы: `sent` — ушло; `failed` — сервер отказал, письма нет: видно в ленте, «Отправить
снова»; `unknown` — связь оборвалась, в «Отправленных» письма не нашли: «Письмо могло уйти.
Проверьте отправленные» с кнопками «Оно ушло» · «Отправить снова»; воркер такое письмо сам
второй раз не шлёт (ERR-SALES-005).

Первый ответ запроса (`first_reply_at`) — первое ушедшее письмо или «Ответил по телефону»;
ставит его `tasks.mark_first_reply` — метрика и задачи «Ответить клиенту» (#1514).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    invalid_transition,
    load_inquiry,
    require_edit,
    sales_config,
    setting_missing,
)
from hospitality.modules.sales.events import SalesMailQueued
from hospitality.modules.sales.mail_feed import (
    BODY_COLUMN,
    SUBJECT_COLUMN,
    load_message,
    message_read,
    require_live_feed,
    seal,
    unseal,
)
from hospitality.modules.sales.mail_models import (
    DeliveryState,
    MessageChannel,
    MessageDirection,
    SalesMessage,
)
from hospitality.modules.sales.mail_schemas import MailDraft, MessageRead
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.tasks import mark_first_reply
from hospitality.platform.config import load_tenant_config
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_mail_sent
from hospitality.shared.ports.mailbox import (
    OutgoingMail,
    SendOutcome,
    build_message_id,
    get_mailbox,
)
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8; spec 0098 §9).
ERR_SALES_MAIL_NOT_SENT: Final = "ERR-SALES-005"
# `References` ответа — не длиннее: длинная цепочка обрезается с начала, как у почтовых программ.
_MAX_REFERENCES: Final = 20
_RETRYABLE: Final = frozenset({DeliveryState.FAILED, DeliveryState.UNKNOWN})


def _key(row_id: uuid.UUID) -> str:
    return row_id.hex


async def send_mail(actor: SalesActor, inquiry_id: uuid.UUID, draft: MailDraft) -> MessageRead:
    """«Отправить»: исходящее в ленту и в очередь воркера. Ящик отдела не задан — 008."""
    config = await sales_config(actor)
    async with session_scope() as session:
        inquiry = await load_inquiry(session, actor, inquiry_id, edit=True)
        behalf = require_edit(actor, inquiry.department)
        require_live_feed(inquiry)
        box = config.sales.mailbox_of(inquiry.department)
        if box is None:
            raise setting_missing("Department mailbox is not configured")
        in_reply_to, references = await _thread(session, inquiry.id, box.address)
        row_id = uuid.uuid4()
        row = SalesMessage(
            id=row_id,
            inquiry_id=inquiry.id,
            department=inquiry.department,
            channel=MessageChannel.MAIL,
            direction=MessageDirection.OUT,
            mailbox=box.address,
            external_id=build_message_id(_key(row_id), box.address),
            thread_ids=[*([in_reply_to] if in_reply_to else []), *references],
            from_address=box.address,
            to_addresses=draft.to,
            cc_addresses=draft.cc,
            subject_ciphertext=seal(draft.subject, row_id, SUBJECT_COLUMN),
            body_ciphertext=seal(draft.text, row_id, BODY_COLUMN),
            attachments=[],
            occurred_at=utc_now(),
            delivery=DeliveryState.QUEUED,
            created_by_user_id=actor.user_id,
            on_behalf_of_user_id=behalf,
        )
        session.add(row)
        await session.flush()
        await publish(session, SalesMailQueued(message_id=row.id, inquiry_id=inquiry.id))
        read = message_read(row)
    logger.info(
        "sales.mail_queued",
        message_id=str(read.id),
        inquiry_id=str(inquiry_id),
        recipients=len(draft.to) + len(draft.cc),
        **acting(actor, read.department),
    )
    return read


async def _thread(
    session: AsyncSession, inquiry_id: uuid.UUID, mailbox: str
) -> tuple[str | None, list[str]]:
    """Ответ в цепочку последнего письма клиента в этом ящике; писем нет — новое письмо."""
    last = await session.scalar(
        select(SalesMessage)
        .where(
            SalesMessage.inquiry_id == inquiry_id,
            SalesMessage.mailbox == mailbox,
            SalesMessage.direction == MessageDirection.IN,
        )
        .order_by(SalesMessage.occurred_at.desc())
        .limit(1)
    )
    if last is None:
        return None, []
    references = list(dict.fromkeys([*last.thread_ids, last.external_id]))
    return last.external_id, references[-_MAX_REFERENCES:]


async def deliver_queued_mail(event: SalesMailQueued) -> None:
    """Подписчик outbox: отправить письмо из очереди и записать исход. Уже не `queued` —
    повтор доставки события, ничего не делаем (P-8). Исключение порта — outbox повторит
    тем же ключом."""
    async with session_scope() as session:
        row = await session.get(SalesMessage, event.message_id)
        if row is None or row.delivery is not DeliveryState.QUEUED:
            return
        if row.anonymized_at is not None:
            # Стёрто в очереди: адресатов и текста нет — не отправить, а не падать до мёртвой
            # буквы outbox.
            row.delivery = DeliveryState.FAILED
            logger.info("sales.mail_dropped_anonymized", message_id=str(event.message_id))
            return
        mail = OutgoingMail(
            to_addresses=tuple(row.to_addresses),
            cc_addresses=tuple(row.cc_addresses),
            subject=unseal(row.subject_ciphertext, row.id, SUBJECT_COLUMN) or "",
            text=unseal(row.body_ciphertext, row.id, BODY_COLUMN) or "",
            in_reply_to=row.thread_ids[0] if row.thread_ids else None,
            references=tuple(row.thread_ids[1:]),
        )
        mailbox = row.mailbox
    result = await get_mailbox().send_message(
        current_tenant_id(), mailbox, mail, idempotency_key=_key(event.message_id)
    )
    now = utc_now()
    async with session_scope() as session:
        row = await session.scalar(
            select(SalesMessage).where(SalesMessage.id == event.message_id).with_for_update()
        )
        if row is None or row.delivery is not DeliveryState.QUEUED:
            return
        row.delivery = DeliveryState(result.outcome.value)
        if result.outcome is not SendOutcome.FAILED:
            row.delivered_at = result.sent_at or now
        if result.outcome is SendOutcome.SENT:
            await _first_reply(session, row.inquiry_id, row.delivered_at or now)
    record_sales_mail_sent(result.outcome.value)
    log = logger.info if result.outcome is SendOutcome.SENT else logger.warning
    log(
        "sales.mail_delivered" if result.outcome is SendOutcome.SENT else "sales.mail_not_sent",
        message_id=str(event.message_id),
        inquiry_id=str(event.inquiry_id),
        outcome=result.outcome.value,
        error_code=None if result.outcome is SendOutcome.SENT else ERR_SALES_MAIL_NOT_SENT,
    )


async def _first_reply(
    session: AsyncSession,
    inquiry_id: uuid.UUID | None,
    moment: datetime,
    by_user_id: uuid.UUID | None = None,
) -> None:
    """Первого ответа не было — `mark_first_reply` задач (#1514): время, метрика, задачи
    «Ответить клиенту» закрыты. Был позже ушедшего письма — время сдвигается к письму."""
    if inquiry_id is None:
        return
    inquiry = await session.get(SalesInquiry, inquiry_id, with_for_update=True)
    if inquiry is None:
        return
    if inquiry.first_reply_at is None:
        config = await load_tenant_config(session, current_tenant_id())
        if config is not None:
            await mark_first_reply(session, inquiry, moment, config, by_user_id=by_user_id)
            return
    if inquiry.first_reply_at is None or moment < inquiry.first_reply_at:
        inquiry.first_reply_at = moment


async def retry_mail(actor: SalesActor, message_id: uuid.UUID) -> MessageRead:
    """«Отправить снова» у `failed` или `unknown`: снова в очередь тем же ключом — письмо,
    которое всё-таки ушло, адаптер найдёт в «Отправленных», второго не будет."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await _own_outgoing(session, actor, message_id)
        if row.delivery not in _RETRYABLE:
            raise invalid_transition(f"Message is {row.delivery}")
        if row.anonymized_at is not None:
            raise invalid_transition("Message is anonymized: no recipients left")
        row.delivery = DeliveryState.QUEUED
        assert row.inquiry_id is not None  # исходящее пишется только в запрос
        await publish(session, SalesMailQueued(message_id=row.id, inquiry_id=row.inquiry_id))
        read = message_read(row)
    logger.info("sales.mail_requeued", message_id=str(message_id), **acting(actor, read.department))
    return read


async def confirm_mail_sent(actor: SalesActor, message_id: uuid.UUID) -> MessageRead:
    """«Оно ушло» у `unknown`: менеджер нашёл письмо в «Отправленных» сам."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await _own_outgoing(session, actor, message_id)
        if row.delivery is not DeliveryState.UNKNOWN:
            raise invalid_transition(f"Message is {row.delivery}")
        row.delivery = DeliveryState.SENT
        row.delivery_confirmed_by_user_id = actor.user_id
        await _first_reply(
            session, row.inquiry_id, row.delivered_at or row.occurred_at, actor.user_id
        )
        read = message_read(row)
    logger.info(
        "sales.mail_confirmed_sent", message_id=str(message_id), **acting(actor, read.department)
    )
    return read


async def _own_outgoing(
    session: AsyncSession, actor: SalesActor, message_id: uuid.UUID
) -> SalesMessage:
    row = await load_message(session, actor, message_id, for_update=True)
    if row.direction is not MessageDirection.OUT:
        raise invalid_transition("Only an outgoing letter is delivered")
    require_edit(actor, row.department)
    return row


async def mark_replied_by_phone(actor: SalesActor, inquiry_id: uuid.UUID) -> datetime:
    """«Ответил по телефону»: первый ответ — сейчас; уже был — прежнее время (P-8)."""
    await sales_config(actor)
    async with session_scope() as session:
        inquiry = await load_inquiry(session, actor, inquiry_id, edit=True)
        await _first_reply(session, inquiry.id, utc_now(), actor.user_id)
        await session.flush()
        await session.refresh(inquiry)
        assert inquiry.first_reply_at is not None
        moment = inquiry.first_reply_at
        department = inquiry.department
    logger.info("sales.replied_by_phone", inquiry_id=str(inquiry_id), **acting(actor, department))
    return moment
