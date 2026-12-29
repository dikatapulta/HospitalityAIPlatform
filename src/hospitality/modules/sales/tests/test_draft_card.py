"""Карточка для черновика письма (spec 0098 §7; #1517): кому она отдаётся и когда клиенту можно
назвать суммы — теми же условиями, что у «Отправить клиенту» (spec 0106 §4, spec 0098 §5)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.quote_models import SalesQuote
from hospitality.modules.sales.tests.conftest import (
    ROOMS_MAILBOX,
    Hotel,
    MailboxJournal,
    configure,
    create,
    hotel_today,
    letter,
    make_hotel,
    quote_draft,
    rooms_inquiry,
)
from hospitality.modules.sales.tests.test_quotes import LETTERHEAD
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Price = sales_api.DraftPrice


async def _price(hotel: Hotel, inquiry_id: Any) -> sales_api.DraftPrice:
    return (await sales_api.get_draft_card(hotel.rooms, inquiry_id)).price


async def test_group_sums_open_only_when_the_offer_may_be_sent(hotel: Hotel) -> None:
    """Группа: расчёта нет → не утверждена → утверждена, но PMS не проверена → можно."""
    await configure(hotel.tenant_id, letterhead=LETTERHEAD)
    group = await create(hotel, rooms_inquiry(30))
    with tenant_context(hotel.tenant_id):
        assert await _price(hotel, group.id) is Price.MISSING
        quote = await sales_api.save_quote_draft(hotel.rooms, group.id, quote_draft())
        assert await _price(hotel, group.id) is Price.UNAPPROVED
        await sales_api.submit_quote(hotel.rooms, quote.id)
        assert await _price(hotel, group.id) is Price.UNAPPROVED
        await sales_api.approve_quote(hotel.rooms_head, quote.id, sales_api.QuoteApproval())
        assert await _price(hotel, group.id) is Price.UNCHECKED
        await sales_api.mark_availability_checked(hotel.rooms, group.id)
        assert await _price(hotel, group.id) is Price.OPEN
        await sales_api.send_quote(hotel.rooms, quote.id)
        card = await sales_api.get_draft_card(hotel.rooms, group.id)
        assert (card.price, card.offer_sent_on) == (Price.OPEN, hotel_today())

        async with session_scope() as session:
            await session.execute(
                update(SalesQuote).values(valid_until=hotel_today() - timedelta(days=1))
            )
        assert await _price(hotel, group.id) is Price.EXPIRED


async def test_booking_by_agreement_needs_no_approval_and_a_cheaper_one_does(
    hotel: Hotel,
) -> None:
    today = hotel_today()
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО Клиент"),
        )
        contact = await sales_api.add_contact(
            hotel.rooms,
            client.id,
            sales_api.ContactInput(
                full_name="Айгерим Образцова",
                phone="+7 701 000 00 00",
                email="a@client.test",
                language="kk",
            ),
        )
        await sales_api.add_agreement(
            hotel.rooms,
            client.id,
            sales_api.AgreementInput(
                number="Д-1",
                valid_from=today,
                valid_to=today + timedelta(days=365),
                rates=[sales_api.AgreementRate(room_type="Стандарт", rate=Decimal("25000"))],
                payment_terms="по счёту",
            ),
        )
        booking = await sales_api.create_inquiry(
            hotel.rooms, rooms_inquiry(4, client_id=client.id, contact_id=contact.id)
        )
        await sales_api.save_quote_draft(hotel.rooms, booking.id, quote_draft(4))
        card = await sales_api.get_draft_card(hotel.rooms, booking.id)
        assert card.price is Price.OPEN
        assert card.agreement is not None and card.agreement.payment_terms == "по счёту"
        assert (card.client_name, card.contact_name) == ("ТОО Клиент", "Айгерим Образцова")
        assert card.contact_language == "kk"
        assert set(card.private) == {
            "ТОО Клиент",
            "Айгерим Образцова",
            "+7 701 000 00 00",
            "a@client.test",
        }
        await sales_api.save_quote_draft(hotel.rooms, booking.id, quote_draft(4, price="20000"))
        assert await _price(hotel, booking.id) is Price.UNAPPROVED


async def test_last_letter_of_the_client_is_read_for_the_answer(
    mail_hotel: Hotel, fake_mailbox: MailboxJournal
) -> None:
    """Берётся последнее входящее: ни письмо отеля, ни более старое; без письма — 001."""
    with tenant_context(mail_hotel.tenant_id):
        client = await sales_api.create_client(
            mail_hotel.rooms,
            sales_api.ClientCreate(kind=sales_api.ClientKind.PRIVATE, name="Айгерим Образцова"),
        )
        contact = sales_api.ContactInput(full_name="Айгерим", email="client@company.test")
        await sales_api.add_contact(mail_hotel.rooms, client.id, contact)
        inquiry = await sales_api.create_inquiry(
            mail_hotel.rooms, rooms_inquiry(30, client_id=client.id)
        )
        assert not await sales_api.has_client_letter(mail_hotel.rooms, inquiry.id)
        with pytest.raises(AppError) as error:
            await sales_api.get_client_letter(mail_hotel.rooms, inquiry.id)
        assert error.value.code == sales_api.ERR_SALES_NOT_FOUND
    for key, minutes_ago in (("new", 5), ("old", 50)):
        mail = letter(key, subject=f"Тема {key}", text=f"Письмо {key}", minutes_ago=minutes_ago)
        fake_mailbox.deliver(mail_hotel.tenant_id, ROOMS_MAILBOX, mail)
    await sales_api.sync_mailboxes()
    with tenant_context(mail_hotel.tenant_id):
        await sales_api.send_mail(
            mail_hotel.rooms,
            inquiry.id,
            sales_api.MailDraft(to=["client@company.test"], subject="Ответ", text="От отеля"),
        )
        found = await sales_api.get_client_letter(mail_hotel.rooms, inquiry.id)
        assert (found.subject, found.text) == ("Тема new", "Письмо new")
        assert set(found.addresses) == {"client@company.test", ROOMS_MAILBOX}
        assert "Письмо new" not in repr(found)
        assert await sales_api.has_client_letter(mail_hotel.rooms, inquiry.id)
        for actor, code in (
            (mail_hotel.viewer, sales_api.ERR_SALES_FORBIDDEN),
            (mail_hotel.events, sales_api.ERR_SALES_NOT_FOUND),
        ):
            with pytest.raises(AppError) as error:
                await sales_api.get_client_letter(actor, inquiry.id)
            assert error.value.code == code
        # Частный заказчик — человек, а не название.
        known = (await sales_api.get_draft_card(mail_hotel.rooms, inquiry.id)).known
        assert set(known.people) == {"Айгерим Образцова", "Айгерим"}
        assert known.organizations == ()


async def test_group_gets_no_agreement_terms(hotel: Hotel) -> None:
    """Договорной тариф группе не подставляется (§5) — и условия договора в письмо тоже."""
    today = hotel_today()
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate(kind=sales_api.ClientKind.AGENCY, name="Агентство"),
        )
        await sales_api.add_agreement(
            hotel.rooms,
            client.id,
            sales_api.AgreementInput(
                number="Д-2", valid_from=today, valid_to=today + timedelta(days=365)
            ),
        )
        group = await sales_api.create_inquiry(hotel.rooms, rooms_inquiry(30, client_id=client.id))
        assert (await sales_api.get_draft_card(hotel.rooms, group.id)).agreement is None


async def test_card_is_for_those_who_lead_an_open_inquiry(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(30))
    with tenant_context(hotel.tenant_id):
        for actor, code in (
            (hotel.viewer, sales_api.ERR_SALES_FORBIDDEN),
            (hotel.events, sales_api.ERR_SALES_NOT_FOUND),
            (hotel.nobody, sales_api.ERR_SALES_NOT_FOUND),
        ):
            with pytest.raises(AppError) as error:
                await sales_api.get_draft_card(actor, group.id)
            assert error.value.code == code

        async with session_scope() as session:
            await session.execute(
                update(SalesInquiry)
                .where(SalesInquiry.id == group.id)
                .values(anonymized_at=utc_now())
            )
        with pytest.raises(AppError) as error:
            await sales_api.get_draft_card(hotel.rooms, group.id)
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION


async def test_closed_inquiry_and_foreign_hotel_have_no_card(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(30))
    other = await make_hotel("hotel-other")
    with tenant_context(other.tenant_id), pytest.raises(AppError) as error:
        await sales_api.get_draft_card(other.rooms, group.id)
    assert error.value.code == sales_api.ERR_SALES_NOT_FOUND

    with tenant_context(hotel.tenant_id):
        await sales_api.change_inquiry_status(
            hotel.rooms,
            group.id,
            sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="price"),
        )
        with pytest.raises(AppError) as error:
            await sales_api.get_draft_card(hotel.rooms, group.id)
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
