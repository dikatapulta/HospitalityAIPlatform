"""Коммерческое предложение (spec 0106 §8): версии-снимки, утверждение, своё предложение,
принятие новой версии, истечение срока, доступ и отметки шагов."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import update

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.quote_models import SalesQuote
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    add_member,
    configure,
    create,
    hotel_today,
    make_hotel,
    rooms_inquiry,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Status = sales_api.QuoteStatus
Key = sales_api.MilestoneKey
LETTERHEAD = {
    "name": "Отель «Пилот»",
    "address": "Алматы, проспект Тестовый, 1",
    "phone": "+7 700 000 00 00",
    "email": "sales@hotel.example",
}


def draft(rooms: int = 30, price: str | None = "25000", **line: Any) -> sales_api.QuoteDraftInput:
    check_in = hotel_today() + timedelta(days=30)
    return sales_api.QuoteDraftInput.model_validate(
        {
            "lines": [
                {
                    "kind": "room",
                    "room_type": "Стандарт",
                    "rooms": rooms,
                    "check_in": check_in,
                    "check_out": check_in + timedelta(days=5),
                    "price": price,
                    **line,
                }
            ],
            "payment_terms": "Предоплата 50 % за 14 дней до заезда",
        }
    )


async def _error(call: Any) -> AppError:
    with pytest.raises(AppError) as error:
        await call
    return error.value


@pytest.fixture
async def letterhead(hotel: Hotel) -> Hotel:
    await configure(
        hotel.tenant_id, group_manager_ids=[str(hotel.group_manager.user_id)], letterhead=LETTERHEAD
    )
    return hotel


async def test_draft_is_the_only_editable_version(letterhead: Hotel) -> None:
    hotel = letterhead
    group = await create(hotel, rooms_inquiry(30))
    with tenant_context(hotel.tenant_id):
        v1 = await sales_api.save_quote_draft(hotel.rooms, group.id, draft())
        assert (v1.version, v1.status, v1.total) == (1, Status.DRAFT, Decimal("3750000.00"))
        assert v1.valid_until == hotel_today() + timedelta(days=7)
        assert v1.label == "КП П-1/1" and v1.complete
        v1 = await sales_api.save_quote_draft(hotel.rooms, group.id, draft(rooms=28))
        assert (v1.version, v1.lines[0].rooms) == (1, 28)
        await sales_api.submit_quote(hotel.rooms, v1.id)
        error = await _error(sales_api.save_quote_draft(hotel.rooms, group.id, draft()))
        assert error.code == sales_api.ERR_SALES_QUOTE_NOT_DRAFT
        await sales_api.approve_quote(hotel.rooms_head, v1.id, sales_api.QuoteApproval())
        await sales_api.mark_availability_checked(hotel.rooms, group.id)
        await sales_api.send_quote(hotel.rooms, v1.id)
        v2 = await sales_api.revise_quote(hotel.rooms, v1.id)
        assert (v2.version, v2.status, v2.lines[0].rooms) == (2, Status.DRAFT, 28)
        assert await sales_api.revise_quote(hotel.rooms, v2.id) == v2  # уже черновик (P-8)
        error = await _error(sales_api.revise_quote(hotel.rooms, v1.id))
        assert error.code == sales_api.ERR_SALES_INVALID_TRANSITION
        v2 = await sales_api.save_quote_draft(hotel.rooms, group.id, draft(rooms=18))
        versions = await sales_api.list_quotes(hotel.viewer, group.id)
    assert [(q.version, q.status) for q in versions] == [(2, Status.DRAFT), (1, Status.REPLACED)]
    old = versions[1]
    assert (old.replaced_by_version, old.lines[0].rooms, old.total) == (
        2,
        28,
        Decimal("3500000.00"),
    )
    assert old.status_label == "Заменено версией 2"
    assert [c.field for c in versions[0].changes] == ["line:1", "total"]


async def test_group_needs_approval_booking_by_agreement_does_not(letterhead: Hotel) -> None:
    hotel = letterhead
    today = hotel_today()
    with tenant_context(hotel.tenant_id):
        client = await sales_api.create_client(
            hotel.rooms,
            sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name="ТОО Клиент"),
        )
        await sales_api.add_agreement(
            hotel.rooms,
            client.id,
            sales_api.AgreementInput(
                number="Д-1",
                valid_from=today,
                valid_to=today + timedelta(days=365),
                rates=[sales_api.AgreementRate(room_type="Стандарт", rate=Decimal("25000"))],
            ),
        )
        group = await sales_api.create_inquiry(hotel.rooms, rooms_inquiry(30))
        quote = await sales_api.save_quote_draft(hotel.rooms, group.id, draft())
        error = await _error(sales_api.send_quote(hotel.rooms, quote.id))
        assert error.code == sales_api.ERR_SALES_QUOTE_NOT_APPROVED
        pending = await sales_api.submit_quote(hotel.rooms, quote.id)
        assert pending.needs_approval
        error = await _error(sales_api.send_quote(hotel.rooms, quote.id))
        assert error.code == sales_api.ERR_SALES_QUOTE_NOT_APPROVED

        booking = await sales_api.create_inquiry(hotel.rooms, rooms_inquiry(3, client_id=client.id))
        at_rate = await sales_api.save_quote_draft(hotel.rooms, booking.id, draft(3))
        sent = await sales_api.send_quote(hotel.rooms, at_rate.id)
        assert (sent.status, sent.needs_approval) == (Status.SENT, False)
        card = await sales_api.get_inquiry(hotel.rooms, booking.id)
        assert [(m.key, m.value) for m in card.milestones] == [(Key.OFFER_SENT, "КП П-2/1")]

        lower = await sales_api.create_inquiry(hotel.rooms, rooms_inquiry(3, client_id=client.id))
        below = await sales_api.save_quote_draft(hotel.rooms, lower.id, draft(3, price="24000"))
        error = await _error(sales_api.send_quote(hotel.rooms, below.id))
        assert error.code == sales_api.ERR_SALES_QUOTE_NOT_APPROVED


async def test_author_approves_own_only_without_second_approver(letterhead: Hotel) -> None:
    hotel = letterhead
    with tenant_context(hotel.tenant_id):
        by_member = await create(hotel, rooms_inquiry(30))
        quote = await sales_api.save_quote_draft(hotel.rooms, by_member.id, draft())
        await sales_api.submit_quote(hotel.rooms, quote.id)
        error = await _error(
            sales_api.approve_quote(hotel.rooms, quote.id, sales_api.QuoteApproval())
        )
        assert error.code == sales_api.ERR_SALES_FORBIDDEN
        returned = await sales_api.return_quote(
            hotel.rooms_head, quote.id, sales_api.QuoteReturn(comment="Цена ниже порога")
        )
        assert (returned.status, returned.return_comment) == (Status.DRAFT, "Цена ниже порога")
        await sales_api.submit_quote(hotel.rooms, quote.id)
        approved = await sales_api.approve_quote(
            hotel.rooms_head, quote.id, sales_api.QuoteApproval()
        )
        assert (approved.status, approved.approved_by_author) == (Status.APPROVED, False)

        own = await create(hotel, rooms_inquiry(30), hotel.rooms_head)
        mine = await sales_api.save_quote_draft(hotel.rooms_head, own.id, draft())
        await sales_api.submit_quote(hotel.rooms_head, mine.id)
        error = await _error(
            sales_api.approve_quote(hotel.rooms_head, mine.id, sales_api.QuoteApproval())
        )
        assert error.status_code == 422  # один утверждающий — только с комментарием
        approval = sales_api.QuoteApproval(comment="Руководитель в отделе один")
        mine_read = await sales_api.approve_quote(hotel.rooms_head, mine.id, approval)
        assert mine_read.approved_by_author
        card = await sales_api.get_inquiry(hotel.rooms, own.id)
        assert (card.milestones[0].key, card.milestones[0].value) == (
            Key.PRICE_APPROVED,
            "утверждено автором",
        )

    second_head = await add_member(hotel.tenant_id, ["rooms:head"])
    with tenant_context(hotel.tenant_id):
        again = await create(hotel, rooms_inquiry(30), hotel.rooms_head)
        quote = await sales_api.save_quote_draft(hotel.rooms_head, again.id, draft())
        await sales_api.submit_quote(hotel.rooms_head, quote.id)
        error = await _error(sales_api.approve_quote(hotel.rooms_head, quote.id, approval))
        assert error.code == sales_api.ERR_SALES_QUOTE_OWN_APPROVAL
        done = await sales_api.approve_quote(second_head, quote.id, sales_api.QuoteApproval())
    assert not done.approved_by_author


async def test_price_approver_is_the_permission_not_the_level(letterhead: Hotel) -> None:
    """Утверждает полномочие `approve_price` (spec 0108 §3): сотрудник с «+approve_price» —
    второй утверждающий, руководитель с «-approve_price» не утверждает."""
    hotel = letterhead
    approver = await add_member(hotel.tenant_id, ["rooms:member", "+approve_price"])
    stripped = await add_member(hotel.tenant_id, ["rooms:head", "-approve_price"])
    with tenant_context(hotel.tenant_id):
        own = await create(hotel, rooms_inquiry(30), hotel.rooms_head)
        mine = await sales_api.save_quote_draft(hotel.rooms_head, own.id, draft())
        await sales_api.submit_quote(hotel.rooms_head, mine.id)
        approval = sales_api.QuoteApproval(comment="Сам")
        error = await _error(sales_api.approve_quote(hotel.rooms_head, mine.id, approval))
        assert error.code == sales_api.ERR_SALES_QUOTE_OWN_APPROVAL
        error = await _error(sales_api.approve_quote(stripped, mine.id, sales_api.QuoteApproval()))
        assert error.code == sales_api.ERR_SALES_FORBIDDEN
        done = await sales_api.approve_quote(approver, mine.id, sales_api.QuoteApproval())
    assert (done.status, done.approved_by_author) == (Status.APPROVED, False)


async def _sent_group(hotel: Hotel, rooms: int = 30) -> tuple[Any, Any]:
    group = await create(hotel, rooms_inquiry(rooms))
    quote = await sales_api.save_quote_draft(hotel.rooms, group.id, draft(rooms))
    await sales_api.submit_quote(hotel.rooms, quote.id)
    await sales_api.approve_quote(hotel.rooms_head, quote.id, sales_api.QuoteApproval())
    await sales_api.mark_availability_checked(hotel.rooms, group.id)
    return group, await sales_api.send_quote(hotel.rooms, quote.id)


async def test_accepted_stays_in_force_until_new_version_accepted(letterhead: Hotel) -> None:
    hotel = letterhead
    yes = sales_api.QuoteAnswer(accepted=True, basis="Письмо клиента от 17.12")
    with tenant_context(hotel.tenant_id):
        group, v1 = await _sent_group(hotel)
        card = await sales_api.get_inquiry(hotel.rooms, group.id)
        assert [m.key for m in card.milestones] == [Key.PRICE_APPROVED, Key.OFFER_SENT]
        assert card.next_step is Key.OPERA_BLOCK
        v1 = await sales_api.mark_quote_answer(hotel.rooms, v1.id, yes)
        assert await sales_api.mark_quote_answer(hotel.rooms, v1.id, yes) == v1  # P-8
        v2 = await sales_api.revise_quote(hotel.rooms, v1.id)
        v2 = await sales_api.save_quote_draft(hotel.rooms, group.id, draft(18))
        card = await sales_api.get_inquiry(hotel.rooms, group.id)
        assert [m.key for m in card.milestones] == [Key.OFFER_ACCEPTED]
        assert card.next_step is Key.PRICE_APPROVED  # новую версию утверждают заново
        versions = await sales_api.list_quotes(hotel.rooms, group.id)
        assert [(q.version, q.status) for q in versions] == [
            (2, Status.DRAFT),
            (1, Status.ACCEPTED),
        ]
        await sales_api.submit_quote(hotel.rooms, v2.id)
        await sales_api.approve_quote(hotel.rooms_head, v2.id, sales_api.QuoteApproval())
        error = await _error(sales_api.send_quote(hotel.rooms, v2.id))
        assert error.code == sales_api.ERR_SALES_AVAILABILITY_UNCHECKED  # 18 номеров — проверить
        await sales_api.mark_availability_checked(hotel.rooms, group.id)
        await sales_api.send_quote(hotel.rooms, v2.id)
        await sales_api.mark_quote_answer(hotel.rooms, v2.id, yes)
        versions = await sales_api.list_quotes(hotel.rooms, group.id)
    assert [(q.version, q.status, q.total) for q in versions] == [
        (2, Status.ACCEPTED, Decimal("2250000.00")),
        (1, Status.REPLACED, Decimal("3750000.00")),
    ]


async def test_expired_quote_is_not_accepted_and_pass_is_idempotent(letterhead: Hotel) -> None:
    hotel = letterhead
    yes = sales_api.QuoteAnswer(accepted=True, basis="по телефону")
    with tenant_context(hotel.tenant_id):
        group, sent = await _sent_group(hotel)
        async with session_scope() as session:
            await session.execute(
                update(SalesQuote)
                .where(SalesQuote.id == sent.id)
                .values(valid_until=hotel_today() - timedelta(days=1))
            )
        error = await _error(sales_api.mark_quote_answer(hotel.rooms, sent.id, yes))
        assert error.code == sales_api.ERR_SALES_QUOTE_EXPIRED
    assert await sales_api.expire_quotes() == 1
    assert await sales_api.expire_quotes() == 0
    with tenant_context(hotel.tenant_id):
        (expired,) = await sales_api.list_quotes(hotel.rooms, group.id)
        assert expired.status is Status.EXPIRED
        error = await _error(sales_api.mark_quote_answer(hotel.rooms, sent.id, yes))
        assert error.code == sales_api.ERR_SALES_INVALID_TRANSITION
        assert (await sales_api.get_inquiry(hotel.rooms, group.id)).milestones == []
        renewed = await sales_api.revise_quote(hotel.rooms, sent.id)  # «Продлить»
    assert (renewed.version, renewed.valid_until) == (2, hotel_today() + timedelta(days=7))
    past = draft().model_copy(update={"valid_until": hotel_today() - timedelta(days=1)})
    with tenant_context(hotel.tenant_id):
        error = await _error(sales_api.save_quote_draft(hotel.rooms, group.id, past))
    assert error.code == sales_api.ERR_SALES_QUOTE_EXPIRED


async def test_send_needs_letterhead_and_prices(hotel: Hotel) -> None:
    booking = await create(hotel, rooms_inquiry(3))
    with tenant_context(hotel.tenant_id):
        quote = await sales_api.save_quote_draft(hotel.rooms, booking.id, draft(3, price=None))
        assert not quote.complete
        error = await _error(sales_api.send_quote(hotel.rooms, quote.id))
        assert error.code == sales_api.ERR_SALES_LETTERHEAD_MISSING
        error = await _error(sales_api.render_quote_pdf(hotel.rooms, quote.id))
        assert error.code == sales_api.ERR_SALES_LETTERHEAD_MISSING
        error = await _error(sales_api.submit_quote(hotel.rooms, quote.id))
        assert error.status_code == 422


async def test_access_other_department_and_other_hotel(letterhead: Hotel) -> None:
    hotel = letterhead
    rooms = await create(hotel, rooms_inquiry(30))
    with tenant_context(hotel.tenant_id):
        quote = await sales_api.save_quote_draft(hotel.rooms, rooms.id, draft())
        linked = await sales_api.create_inquiry(
            hotel.rooms,
            sales_api.InquiryCreate(
                department=sales_api.SalesDepartment.EVENTS,
                source=sales_api.InquirySource.MAIL,
                summary="Банкет группы",
                linked_inquiry_id=rooms.id,
            ),
        )
        assert linked.linked_inquiry_id == rooms.id
        # Другой отдел по связи видит карточку связи, но не версии и суммы (spec 0108 §3).
        for call in (
            sales_api.list_quotes(hotel.events, rooms.id),
            sales_api.render_quote_pdf(hotel.events, quote.id),
        ):
            assert (await _error(call)).code == sales_api.ERR_SALES_NOT_FOUND
        error = await _error(sales_api.submit_quote(hotel.events, quote.id))
        assert error.code == sales_api.ERR_SALES_NOT_FOUND  # чужой отдел по связи не правит
        assert (await _error(sales_api.render_quote_pdf(hotel.viewer, quote.id))).code == (
            sales_api.ERR_SALES_FORBIDDEN
        )
        assert len(await sales_api.list_quotes(hotel.viewer, rooms.id)) == 1
    other = await make_hotel("hotel-sales-other", letterhead=LETTERHEAD)
    with tenant_context(other.tenant_id):
        error = await _error(sales_api.revise_quote(other.rooms, quote.id))
        assert error.code == sales_api.ERR_SALES_NOT_FOUND
        async with session_scope() as session:
            assert await session.get(SalesQuote, quote.id) is None  # RLS
