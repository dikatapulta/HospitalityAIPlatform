"""Отправка из карточки: очередь outbox, исход доставки, «Отправить снова», «Оно ушло», первый
ответ (spec 0098 §7, spec 0100 §3)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.mail_scrub import scrub_messages
from hospitality.modules.sales.tests.conftest import (
    ROOMS_MAILBOX,
    Hotel,
    MailboxJournal,
    configure,
    create,
    letter,
    rooms_inquiry,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context

DRAFT = sales_api.MailDraft(
    to=["Client@Company.test"], subject="Re: Группа на конференцию", text="Цена во вложении"
)


async def _inquiry_with_letter(hotel: Hotel, fake_mailbox: MailboxJournal) -> uuid.UUID:
    """Запрос, в который пришло письмо клиента: письмо — во «Входящих», «К запросу…»."""
    inquiry = await create(hotel, rooms_inquiry(20))
    fake_mailbox.deliver(hotel.tenant_id, ROOMS_MAILBOX, letter("start"))
    await sales_api.sync_mailboxes()
    with tenant_context(hotel.tenant_id):
        [incoming] = await sales_api.list_inbox(hotel.rooms)
        await sales_api.move_message(hotel.rooms, incoming.id, inquiry.id)
    return inquiry.id


async def _send(hotel: Hotel, inquiry_id: uuid.UUID) -> sales_api.MessageRead:
    with tenant_context(hotel.tenant_id):
        return await sales_api.send_mail(hotel.rooms, inquiry_id, DRAFT)


async def _deliver(hotel: Hotel, sent: sales_api.MessageRead) -> sales_api.MessageRead:
    assert sent.inquiry_id is not None
    with tenant_context(hotel.tenant_id):
        await sales_api.deliver_queued_mail(
            sales_api.SalesMailQueued(message_id=sent.id, inquiry_id=sent.inquiry_id)
        )
        return await sales_api.get_message(hotel.rooms, sent.id)


async def _first_reply(hotel: Hotel, inquiry_id: uuid.UUID) -> object:
    with tenant_context(hotel.tenant_id):
        return (await sales_api.inquiry_mail(hotel.rooms, inquiry_id)).first_reply_at


async def test_send_answers_in_thread_once_and_reply_comes_back(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    inquiry_id = await _inquiry_with_letter(mail_hotel, fake_mailbox)
    queued = await _send(mail_hotel, inquiry_id)
    assert queued.delivery is sales_api.DeliveryState.QUEUED
    assert queued.to_addresses == ["client@company.test"]
    with tenant_context(mail_hotel.tenant_id):
        async with session_scope() as session:
            events = list(
                await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.event_name == "sales_mail.queued")
                )
            )
    assert len(events) == 1 and "subject" not in events[0].payload  # текст в outbox не едет
    assert await _first_reply(mail_hotel, inquiry_id) is None
    sent = await _deliver(mail_hotel, queued)
    again = await _deliver(mail_hotel, queued)  # повтор события outbox (P-8)
    assert sent.delivery is again.delivery is sales_api.DeliveryState.SENT
    outbox = fake_mailbox.sent(mail_hotel.tenant_id, ROOMS_MAILBOX)
    assert len(outbox) == 1
    [(message_id, mail)] = outbox.items()
    assert mail.in_reply_to == "<start@company.test>"
    assert mail.references == ("<start@company.test>",)
    assert mail.subject == DRAFT.subject and mail.text == DRAFT.text
    assert await _first_reply(mail_hotel, inquiry_id) == sent.delivered_at
    fake_mailbox.deliver(
        mail_hotel.tenant_id, ROOMS_MAILBOX, letter("answer", reply_to=message_id, minutes_ago=0)
    )
    await sales_api.sync_mailboxes()
    with tenant_context(mail_hotel.tenant_id):
        feed = await sales_api.inquiry_mail(mail_hotel.rooms, inquiry_id)
    assert [m.direction for m in feed.messages] == [
        sales_api.MessageDirection.IN,
        sales_api.MessageDirection.OUT,
        sales_api.MessageDirection.IN,
    ]


async def test_failed_send_is_visible_and_retry_sends_once(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    inquiry = await create(mail_hotel, rooms_inquiry(20))
    fake_mailbox.reject_next_send(mail_hotel.tenant_id, ROOMS_MAILBOX)
    failed = await _deliver(mail_hotel, await _send(mail_hotel, inquiry.id))
    assert failed.delivery is sales_api.DeliveryState.FAILED
    assert await _first_reply(mail_hotel, inquiry.id) is None
    with tenant_context(mail_hotel.tenant_id):
        requeued = await sales_api.retry_mail(mail_hotel.rooms, failed.id)
        assert requeued.delivery is sales_api.DeliveryState.QUEUED
        with pytest.raises(AppError) as twice:
            await sales_api.retry_mail(mail_hotel.rooms, failed.id)
    assert twice.value.code == "ERR-SALES-002"
    sent = await _deliver(mail_hotel, requeued)
    assert sent.delivery is sales_api.DeliveryState.SENT
    assert len(fake_mailbox.sent(mail_hotel.tenant_id, ROOMS_MAILBOX)) == 1
    assert await _first_reply(mail_hotel, inquiry.id) is not None


async def test_unknown_outcome_retry_does_not_send_twice(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    inquiry = await create(mail_hotel, rooms_inquiry(20))
    fake_mailbox.break_next_send(
        mail_hotel.tenant_id, ROOMS_MAILBOX, delivered=True, sent_folder_readable=False
    )
    unknown = await _deliver(mail_hotel, await _send(mail_hotel, inquiry.id))
    assert unknown.delivery is sales_api.DeliveryState.UNKNOWN  # «Проверьте отправленные»
    with tenant_context(mail_hotel.tenant_id):
        requeued = await sales_api.retry_mail(mail_hotel.rooms, unknown.id)
    sent = await _deliver(mail_hotel, requeued)
    assert sent.delivery is sales_api.DeliveryState.SENT
    assert len(fake_mailbox.sent(mail_hotel.tenant_id, ROOMS_MAILBOX)) == 1


async def test_unknown_outcome_confirmed_by_manager(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    inquiry = await create(mail_hotel, rooms_inquiry(20))
    fake_mailbox.break_next_send(
        mail_hotel.tenant_id, ROOMS_MAILBOX, delivered=True, sent_folder_readable=False
    )
    unknown = await _deliver(mail_hotel, await _send(mail_hotel, inquiry.id))
    with tenant_context(mail_hotel.tenant_id):
        with pytest.raises(AppError) as foreign:
            await sales_api.confirm_mail_sent(mail_hotel.events, unknown.id)
        confirmed = await sales_api.confirm_mail_sent(mail_hotel.rooms, unknown.id)
        with pytest.raises(AppError) as twice:
            await sales_api.confirm_mail_sent(mail_hotel.rooms, unknown.id)
    assert foreign.value.code == "ERR-SALES-001"  # чужой отдел письма не видит
    assert twice.value.code == "ERR-SALES-002"
    assert confirmed.delivery is sales_api.DeliveryState.SENT
    assert await _first_reply(mail_hotel, inquiry.id) == unknown.delivered_at


async def test_send_needs_mailbox_and_work_right(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    inquiry = await create(mail_hotel, rooms_inquiry(20))
    with tenant_context(mail_hotel.tenant_id), pytest.raises(AppError) as viewer:
        await sales_api.send_mail(mail_hotel.viewer, inquiry.id, DRAFT)
    assert viewer.value.code == "ERR-SALES-006"
    await configure(mail_hotel.tenant_id, mailboxes=[])
    with tenant_context(mail_hotel.tenant_id):
        with pytest.raises(AppError) as missing:
            await sales_api.send_mail(mail_hotel.rooms, inquiry.id, DRAFT)
        assert (await sales_api.inquiry_mail(mail_hotel.rooms, inquiry.id)).mailbox is None
    assert missing.value.code == "ERR-SALES-008"


async def test_incoming_letter_cannot_be_retried(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    inquiry_id = await _inquiry_with_letter(mail_hotel, fake_mailbox)
    with tenant_context(mail_hotel.tenant_id):
        [incoming] = (await sales_api.inquiry_mail(mail_hotel.rooms, inquiry_id)).messages
        with pytest.raises(AppError) as error:
            await sales_api.retry_mail(mail_hotel.rooms, incoming.id)
    assert error.value.code == "ERR-SALES-002"


async def test_erased_letter_is_not_retried_and_not_sent(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    """Стёртое «Стереть данные человека» письмо без адресатов: «Отправить снова» — 002, а
    стёртое в очереди не роняет доставку до мёртвой буквы outbox (docs/later, PR #1652)."""
    inquiry = await create(mail_hotel, rooms_inquiry(20))
    fake_mailbox.reject_next_send(mail_hotel.tenant_id, ROOMS_MAILBOX)
    failed = await _deliver(mail_hotel, await _send(mail_hotel, inquiry.id))
    queued = await _send(mail_hotel, inquiry.id)
    with tenant_context(mail_hotel.tenant_id):
        async with session_scope() as session:
            assert await scrub_messages(session, [failed.id, queued.id], utc_now()) == 2
        with pytest.raises(AppError) as erased:
            await sales_api.retry_mail(mail_hotel.rooms, failed.id)
    assert erased.value.code == "ERR-SALES-002"
    dropped = await _deliver(mail_hotel, queued)
    assert dropped.delivery is sales_api.DeliveryState.FAILED and dropped.anonymized
    assert fake_mailbox.sent(mail_hotel.tenant_id, ROOMS_MAILBOX) == {}


async def test_phone_reply_sets_first_reply_once(mail_hotel: Hotel) -> None:
    inquiry = await create(mail_hotel, rooms_inquiry(20))
    with tenant_context(mail_hotel.tenant_id):
        first = await sales_api.mark_replied_by_phone(mail_hotel.rooms, inquiry.id)
        again = await sales_api.mark_replied_by_phone(mail_hotel.rooms, inquiry.id)
        with pytest.raises(AppError) as viewer:
            await sales_api.mark_replied_by_phone(mail_hotel.viewer, inquiry.id)
        read = await sales_api.get_inquiry(mail_hotel.rooms, inquiry.id)
    assert first == again == read.first_reply_at
    assert viewer.value.code == "ERR-SALES-006"
