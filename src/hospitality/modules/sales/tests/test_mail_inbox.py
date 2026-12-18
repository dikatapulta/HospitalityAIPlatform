"""«Входящие без запроса»: «Создать запрос», «К запросу…», «Перенести в запрос…», «Не запрос»;
права и изоляция отеля (spec 0098 §7)."""

from __future__ import annotations

import uuid

import pytest

from hospitality.integrations.mailbox.fake import FakeMailboxAdapter
from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (
    ROOMS_MAILBOX,
    Hotel,
    create,
    letter,
    make_hotel,
    rooms_inquiry,
)
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context


async def _incoming(
    hotel: Hotel, fake_mailbox: FakeMailboxAdapter, message_id: str = "m1", subject: str = "Свадьба"
) -> sales_api.MessageRead:
    fake_mailbox.deliver(hotel.tenant_id, ROOMS_MAILBOX, letter(message_id, subject=subject))
    await sales_api.sync_mailboxes()
    with tenant_context(hotel.tenant_id):
        inbox = await sales_api.list_inbox(hotel.rooms)
    return next(m for m in inbox if m.subject == subject)


async def _code(call: object) -> str:
    with pytest.raises(AppError) as error:
        await call  # type: ignore[misc]
    return error.value.code


async def test_create_inquiry_from_letter(
    mail_hotel: Hotel, fake_mailbox: FakeMailboxAdapter
) -> None:
    incoming = await _incoming(mail_hotel, fake_mailbox)
    with tenant_context(mail_hotel.tenant_id):
        client = await sales_api.create_client(
            mail_hotel.rooms,
            sales_api.ClientCreate(kind=sales_api.ClientKind.PRIVATE, name="Айгерим"),
        )
        filed = await sales_api.create_inquiry_from_message(
            mail_hotel.rooms, incoming.id, sales_api.InboxInquiry(client_id=client.id)
        )
        assert filed.inquiry_id is not None
        inquiry = await sales_api.get_inquiry(mail_hotel.rooms, filed.inquiry_id)
        feed = await sales_api.inquiry_mail(mail_hotel.rooms, inquiry.id)
        assert await sales_api.list_inbox(mail_hotel.rooms) == []
        again = await _code(
            sales_api.create_inquiry_from_message(
                mail_hotel.rooms, incoming.id, sales_api.InboxInquiry()
            )
        )
    assert again == "ERR-SALES-002"
    assert inquiry.source is sales_api.InquirySource.MAIL
    assert inquiry.summary == "Свадьба"
    assert inquiry.client_id == client.id
    assert inquiry.manager_user_id == mail_hotel.rooms.user_id  # ведёт нажавший
    assert inquiry.received_at == incoming.occurred_at
    assert [m.id for m in feed.messages] == [incoming.id]
    assert [(m.from_inquiry_id, m.to_number) for m in feed.moves] == [(None, inquiry.number)]


async def test_move_between_inquiries_and_back_to_inbox(
    mail_hotel: Hotel, fake_mailbox: FakeMailboxAdapter
) -> None:
    first = await create(mail_hotel, rooms_inquiry(20))
    second = await create(mail_hotel, rooms_inquiry(30))
    incoming = await _incoming(mail_hotel, fake_mailbox)
    with tenant_context(mail_hotel.tenant_id):
        await sales_api.move_message(mail_hotel.rooms, incoming.id, first.id)
        same = await sales_api.move_message(mail_hotel.rooms, incoming.id, first.id)
        moved = await sales_api.move_message(mail_hotel.rooms_head, incoming.id, second.id)
        first_feed = await sales_api.inquiry_mail(mail_hotel.rooms, first.id)
        second_feed = await sales_api.inquiry_mail(mail_hotel.rooms, second.id)
        back = await sales_api.move_message(mail_hotel.rooms, incoming.id, None)
        inbox = await sales_api.list_inbox(mail_hotel.rooms)
    assert same.inquiry_id == first.id  # тот же запрос — без новой строки переноса
    assert moved.inquiry_id == second.id
    assert first_feed.messages == []
    assert [(m.from_number, m.to_number) for m in first_feed.moves] == [
        (None, first.number),
        (first.number, second.number),
    ]
    assert [m.id for m in second_feed.messages] == [incoming.id]
    assert second_feed.moves[-1].by_user_id == mail_hotel.rooms_head.user_id
    assert back.inquiry_id is None
    assert [m.id for m in inbox] == [incoming.id]


async def test_dismiss_is_idempotent_and_hides_letter(
    mail_hotel: Hotel, fake_mailbox: FakeMailboxAdapter
) -> None:
    incoming = await _incoming(mail_hotel, fake_mailbox)
    inquiry = await create(mail_hotel, rooms_inquiry(20))
    with tenant_context(mail_hotel.tenant_id):
        first = await sales_api.dismiss_message(mail_hotel.rooms, incoming.id)
        again = await sales_api.dismiss_message(mail_hotel.rooms, incoming.id)
        assert await sales_api.list_inbox(mail_hotel.rooms) == []
        moved = await _code(sales_api.move_message(mail_hotel.rooms, incoming.id, inquiry.id))
    assert first.dismissed_at is not None and first.dismissed_at == again.dismissed_at
    assert moved == "ERR-SALES-002"


async def test_rights_and_departments(mail_hotel: Hotel, fake_mailbox: FakeMailboxAdapter) -> None:
    incoming = await _incoming(mail_hotel, fake_mailbox)
    event = await create(
        mail_hotel,
        sales_api.InquiryCreate(
            department=sales_api.SalesDepartment.EVENTS,
            source=sales_api.InquirySource.PHONE,
            summary="Банкет",
        ),
        mail_hotel.events,
    )
    with tenant_context(mail_hotel.tenant_id):
        viewer_sees = await sales_api.list_inbox(mail_hotel.viewer)
        viewer_create = await _code(
            sales_api.create_inquiry_from_message(
                mail_hotel.viewer, incoming.id, sales_api.InboxInquiry()
            )
        )
        viewer_dismiss = await _code(sales_api.dismiss_message(mail_hotel.viewer, incoming.id))
        events_read = await _code(sales_api.get_message(mail_hotel.events, incoming.id))
        to_foreign = await _code(sales_api.move_message(mail_hotel.rooms, incoming.id, event.id))
    assert [m.id for m in viewer_sees] == [incoming.id]  # «смотрит» видит, но не разбирает
    assert (viewer_create, viewer_dismiss) == ("ERR-SALES-006", "ERR-SALES-006")
    assert events_read == "ERR-SALES-001"
    assert to_foreign == "ERR-SALES-001"  # запрос чужого отдела не виден


async def test_outgoing_letter_is_not_moved(
    mail_hotel: Hotel, fake_mailbox: FakeMailboxAdapter
) -> None:
    first = await create(mail_hotel, rooms_inquiry(20))
    second = await create(mail_hotel, rooms_inquiry(30))
    draft = sales_api.MailDraft(to=["a@b.test"], subject="Цена", text="Цена")
    with tenant_context(mail_hotel.tenant_id):
        sent = await sales_api.send_mail(mail_hotel.rooms, first.id, draft)
        moved = await _code(sales_api.move_message(mail_hotel.rooms, sent.id, second.id))
        dismissed = await _code(sales_api.dismiss_message(mail_hotel.rooms, sent.id))
    assert (moved, dismissed) == ("ERR-SALES-002", "ERR-SALES-002")


async def test_other_hotel_does_not_see_letter(
    mail_hotel: Hotel, fake_mailbox: FakeMailboxAdapter
) -> None:
    incoming = await _incoming(mail_hotel, fake_mailbox)
    other = await make_hotel("hotel-other")
    with tenant_context(other.tenant_id):
        assert await sales_api.list_inbox(other.rooms_head) == []
        code = await _code(sales_api.get_message(other.rooms_head, incoming.id))
        missing = await _code(sales_api.get_message(other.rooms_head, uuid.uuid4()))
    assert code == missing == "ERR-SALES-001"
