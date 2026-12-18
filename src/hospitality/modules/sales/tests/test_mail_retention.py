"""Сроки хранения и стирание переписки (spec 0108 §5): письма с лентой запроса, вложения через
срок после закрытия, «Входящие» и «Не запрос» по своим срокам, «Стереть данные человека»
находит письма по адресу и стирает их (слово основателя 18.12, #1516)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.mail_models import SalesMessage
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.tests.conftest import (
    ROOMS_MAILBOX,
    Hotel,
    MailboxJournal,
    create,
    letter,
    rooms_inquiry,
)
from hospitality.platform.files import UploadedFile
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.ports.mailbox import MailAttachment
from hospitality.shared.tenancy import tenant_context

PDF = MailAttachment("Программа.pdf", "application/pdf", b"%PDF-1.4\nprogramme\n")
PERSON = "aigerim@company.test"
LOST = sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="other")


async def _rows(hotel: Hotel) -> list[SalesMessage]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return list(await session.scalars(select(SalesMessage).order_by(SalesMessage.id)))


async def _files(hotel: Hotel) -> int:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return await session.scalar(select(func.count()).select_from(UploadedFile)) or 0


async def _set(hotel: Hotel, model: Any, row_id: uuid.UUID, **values: Any) -> None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(update(model).where(model.id == row_id).values(**values))


async def _run(hotel: Hotel) -> sales_api.SalesRetention:
    with tenant_context(hotel.tenant_id):
        return await sales_api.enforce_sales_retention(utc_now())


async def _filed_letter(hotel: Hotel, fake_mailbox: MailboxJournal, key: str) -> uuid.UUID:
    """Запрос с письмом клиента и вложением: письмо — «К запросу…»."""
    inquiry = await create(hotel, rooms_inquiry(20))
    fake_mailbox.deliver(hotel.tenant_id, ROOMS_MAILBOX, letter(key, attachments=[PDF]))
    await sales_api.sync_mailboxes()
    with tenant_context(hotel.tenant_id):
        [incoming] = await sales_api.list_inbox(hotel.rooms)
        await sales_api.move_message(hotel.rooms, incoming.id, inquiry.id)
        await sales_api.change_inquiry_status(hotel.rooms, inquiry.id, LOST)
    return inquiry.id


async def test_attachments_go_after_term_and_letter_stays(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    inquiry_id = await _filed_letter(mail_hotel, fake_mailbox, "a")
    await _set(mail_hotel, SalesInquiry, inquiry_id, closed_at=utc_now() - timedelta(days=60))
    assert (await _run(mail_hotel)).attachments_deleted == 0  # 60 дней < 90
    await _set(mail_hotel, SalesInquiry, inquiry_id, closed_at=utc_now() - timedelta(days=91))
    first, second = await _run(mail_hotel), await _run(mail_hotel)
    assert (first.attachments_deleted, second.attachments_deleted) == (1, 0)
    assert await _files(mail_hotel) == 0
    with tenant_context(mail_hotel.tenant_id):
        [message] = (await sales_api.inquiry_mail(mail_hotel.rooms, inquiry_id)).messages
    assert message.text == "Нужно 20 номеров на 3 ночи"  # письмо остаётся текстом
    assert [(a.name, a.state, a.file_id) for a in message.attachments] == [
        ("Программа.pdf", sales_api.AttachmentState.DELETED, None)
    ]


async def test_letters_go_with_inquiry_feed_and_late_reply_goes_to_inbox(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    inquiry_id = await _filed_letter(mail_hotel, fake_mailbox, "a")
    await _set(mail_hotel, SalesInquiry, inquiry_id, closed_at=utc_now() - timedelta(days=366))
    assert (await _run(mail_hotel)).inquiries_anonymized == 1
    [row] = await _rows(mail_hotel)
    assert row.anonymized_at is not None and row.inquiry_id == inquiry_id
    assert (row.subject_ciphertext, row.body_ciphertext, row.from_address) == (None, None, None)
    assert (row.to_addresses, row.cc_addresses) == ([], [])
    assert [item["name"] for item in row.attachments] == [None]
    assert row.external_id == "<a@company.test>"  # ключ повтора: ящик не вернёт письмо
    assert await _files(mail_hotel) == 0
    fake_mailbox.deliver(
        mail_hotel.tenant_id, ROOMS_MAILBOX, letter("late", reply_to="<a@company.test>")
    )
    await sales_api.sync_mailboxes()
    draft = sales_api.MailDraft(to=["client@company.test"], subject="Re", text="Здравствуйте")
    with tenant_context(mail_hotel.tenant_id):
        [late] = await sales_api.list_inbox(mail_hotel.rooms)
        # В обезличенную ленту новое письмо не ложится: второй раз проход её не обезличит.
        for call in (
            sales_api.move_message(mail_hotel.rooms, late.id, inquiry_id),
            sales_api.send_mail(mail_hotel.rooms, inquiry_id, draft),
        ):
            with pytest.raises(AppError) as error:
                await call
            assert error.value.code == "ERR-SALES-002"
    assert len(await _rows(mail_hotel)) == 2


async def test_inbox_and_dismissed_letters_expire(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    for key, minutes_ago in (("old", 91 * 24 * 60), ("fresh", 5), ("dismissed", 5)):
        attachments = [PDF] if key == "old" else []
        fake_mailbox.deliver(
            mail_hotel.tenant_id,
            ROOMS_MAILBOX,
            letter(key, subject=key, minutes_ago=minutes_ago, attachments=attachments),
        )
    await sales_api.sync_mailboxes()
    with tenant_context(mail_hotel.tenant_id):
        inbox = {m.subject: m for m in await sales_api.list_inbox(mail_hotel.rooms)}
        await sales_api.dismiss_message(mail_hotel.rooms, inbox["dismissed"].id)
    await _set(
        mail_hotel,
        SalesMessage,
        inbox["dismissed"].id,
        dismissed_at=utc_now() - timedelta(days=29),
    )
    done = await _run(mail_hotel)
    # Старое и его файл; «Не запрос» ещё ждёт.
    assert (done.messages_deleted, done.attachments_deleted) == (1, 1)
    await _set(
        mail_hotel,
        SalesMessage,
        inbox["dismissed"].id,
        dismissed_at=utc_now() - timedelta(days=31),
    )
    done = await _run(mail_hotel)
    assert (done.messages_deleted, done.attachments_deleted) == (1, 0)
    assert [row.id for row in await _rows(mail_hotel)] == [inbox["fresh"].id]
    assert await _files(mail_hotel) == 0


async def test_erase_person_erases_letters_by_address(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    with tenant_context(mail_hotel.tenant_id):
        client = await sales_api.create_client(
            mail_hotel.rooms,
            sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО Ромашка"),
        )
        await sales_api.add_contact(
            mail_hotel.rooms,
            client.id,
            sales_api.ContactInput(full_name="Айгерим Сапарова", phone="+7 701 111 2233"),
        )
        await sales_api.add_contact(
            mail_hotel.rooms,
            client.id,
            sales_api.ContactInput(full_name="Айгерим Сапарова", email=PERSON),
        )
    fake_mailbox.deliver(
        mail_hotel.tenant_id, ROOMS_MAILBOX, letter("own", sender=PERSON, attachments=[PDF])
    )
    fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, letter("other", sender="x@y.test"))
    await sales_api.sync_mailboxes()
    with tenant_context(mail_hotel.tenant_id):
        [inquiry] = await sales_api.list_inquiries(mail_hotel.rooms_head)
        draft = sales_api.MailDraft(to=[PERSON], cc=["boss@company.test"], subject="Цена", text="—")
        await sales_api.send_mail(mail_hotel.rooms, inquiry.id, draft)
        found = await sales_api.find_person(sales_api.PersonQuery(phone="87011112233"))
        assert found.messages == []  # по телефону — контакт без почты: писем не найти
        found = await sales_api.find_person(sales_api.PersonQuery(name="Айгерим Сапарова"))
        assert len(found.contacts) == 2 and len(found.messages) == 2
        done = await sales_api.erase_person(
            sales_api.PersonQuery(name="Айгерим Сапарова"), confirm=found.total
        )
        again = await sales_api.find_person(sales_api.PersonQuery(email=PERSON))
        feed = await sales_api.inquiry_mail(mail_hotel.rooms, inquiry.id)
        inbox = await sales_api.list_inbox(mail_hotel.rooms)
    assert (done.contacts_deleted, done.messages_anonymized) == (2, 2)
    assert again.total == 0
    assert all(m.anonymized and m.subject is None and m.text is None for m in feed.messages)
    assert all(m.to_addresses == [] and m.cc_addresses == [] for m in feed.messages)
    assert [m.from_address for m in inbox] == ["x@y.test"]  # чужое письмо не тронуто
    assert await _files(mail_hotel) == 0
