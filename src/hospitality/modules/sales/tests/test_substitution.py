"""Замещение (spec 0108 §4, §6): срок по дням отеля, не шире замещаемого, «за кого»."""

from __future__ import annotations

from datetime import timedelta

import pytest
from structlog.testing import capture_logs

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    add_member,
    create,
    hotel_today,
    quote_draft,
    rooms_inquiry,
    staff_context,
)
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_sales_access import set_member_sales_access
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

P = sales_api.SalesPermission
ROOMS = sales_api.SalesDepartment.ROOMS
APPROVE = sales_api.QuoteApproval()


def _vacation(
    hotel: Hotel, *, days: tuple[int, int] = (0, 6), permissions: frozenset[P] | None = None
) -> sales_api.SubstitutionCreate:
    today = hotel_today()
    return sales_api.SubstitutionCreate(
        absent_user_id=hotel.rooms_head.user_id,
        deputy_user_id=hotel.rooms.user_id,
        department=ROOMS,
        starts_on=today + timedelta(days=days[0]),
        ends_on=today + timedelta(days=days[1]),
        permissions=permissions or frozenset({P.APPROVE_PRICE, P.ASSIGN}),
    )


async def _deputy(hotel: Hotel) -> sales_api.SalesActor:
    return await sales_api.load_sales_actor(staff_context(hotel, hotel.rooms))


async def test_deputy_acts_for_the_head_during_the_vacation(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(30))
    author = await add_member(hotel.tenant_id, ["rooms:member"])
    with tenant_context(hotel.tenant_id):
        quote = await sales_api.save_quote_draft(author, group.id, quote_draft())
        await sales_api.submit_quote(author, quote.id)
        with pytest.raises(AppError) as error:
            await sales_api.approve_quote(await _deputy(hotel), quote.id, APPROVE)
        assert error.value.code == sales_api.ERR_SALES_FORBIDDEN
        # Руководитель назначает и себе.
        set_ = await sales_api.set_substitution(hotel.rooms_head, _vacation(hotel))
        deputy = await _deputy(hotel)
        assert deputy.on_behalf_of(P.APPROVE_PRICE, ROOMS) == hotel.rooms_head.user_id
        assert deputy.on_behalf_of(P.WORK, ROOMS) is None  # своё полномочие — за себя
        with capture_logs() as logs:
            approved = await sales_api.approve_quote(deputy, quote.id, APPROVE)
        assert approved.approved_by_user_id == hotel.rooms.user_id
        acted = next(e for e in logs if e["event"] == "sales.quote_action")
        assert acted["on_behalf_of_user_id"] == str(hotel.rooms_head.user_id)
        # Действующий заместитель — второй утверждающий: своё руководитель уже не утверждает.
        own = await create(hotel, rooms_inquiry(30), hotel.rooms_head)
        mine = await sales_api.save_quote_draft(hotel.rooms_head, own.id, quote_draft())
        await sales_api.submit_quote(hotel.rooms_head, mine.id)
        with pytest.raises(AppError) as error:
            await sales_api.approve_quote(
                hotel.rooms_head, mine.id, sales_api.QuoteApproval(comment="Сам")
            )
        assert error.value.code == sales_api.ERR_SALES_QUOTE_OWN_APPROVAL
        # Чужой запрос назначает «за» руководителя.
        passed = await sales_api.assign_inquiry_manager(deputy, group.id, hotel.rooms.user_id)
        assert passed.manager_user_id == hotel.rooms.user_id
        listed = await sales_api.list_substitutions(hotel.rooms)
        assert [s.id for s in listed] == [set_.id]
        ended = await sales_api.end_substitution(hotel.rooms_head, set_.id)
        assert ended.ended_at is not None
        assert (await _deputy(hotel)).deputy_for == ()
        assert await sales_api.list_substitutions(hotel.rooms_head) == []


async def test_substitution_rules(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        cases = [
            (hotel.rooms, _vacation(hotel), sales_api.ERR_SALES_FORBIDDEN),
            (hotel.events, _vacation(hotel), sales_api.ERR_SALES_NOT_FOUND),
            (hotel.rooms_head, _vacation(hotel, days=(-5, -1)), sales_api.ERR_SALES_DUE_DATE_PAST),
            (hotel.rooms_head, _vacation(hotel, days=(0, 45)), "ERR-PLATFORM-002"),
            # Не шире, чем у замещаемого: у сотрудника отдела нет `approve_price`.
            (
                hotel.rooms_head,
                _vacation(hotel).model_copy(
                    update={
                        "absent_user_id": hotel.group_manager.user_id,
                        "deputy_user_id": hotel.rooms_head.user_id,
                    }
                ),
                "ERR-PLATFORM-002",
            ),
            (
                hotel.rooms_head,
                _vacation(hotel).model_copy(update={"deputy_user_id": hotel.nobody.user_id}),
                "ERR-PLATFORM-002",
            ),
        ]
        for actor, data, code in cases:
            with pytest.raises(AppError) as error:
                await sales_api.set_substitution(actor, data)
            assert error.value.code == code
        # Менеджер отеля назначает без отметки раздела; ровно 45 дней — можно.
        manager = sales_api.SalesActor.from_staff(
            staff_context(hotel, hotel.nobody, role=StaffRole.MANAGER)
        )
        assert manager.hotel_manager
        await sales_api.set_substitution(manager, _vacation(hotel, days=(0, 44)))


async def test_substitution_ends_by_itself_and_follows_the_absent_mark(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        await sales_api.set_substitution(hotel.rooms_head, _vacation(hotel, days=(1, 3)))
        assert (await _deputy(hotel)).deputy_for == ()  # ещё не началось
        await sales_api.set_substitution(hotel.rooms_head, _vacation(hotel, days=(0, 0)))
        assert len((await _deputy(hotel)).deputy_for) == 1
        # Отметку замещаемого сузили — сузилось и замещение.
        await set_member_sales_access(
            hotel.rooms_head.user_id,
            hotel.tenant_id,
            sales_api.SalesAccess.from_marks(["rooms:head", "-approve_price"]),
            actor_user_id=hotel.rooms_head.user_id,
        )
        (grant,) = (await _deputy(hotel)).deputy_for
        assert grant.permissions == {P.ASSIGN}
        other = await add_member(hotel.tenant_id, ["events:member"])
        assert (await sales_api.load_sales_actor(staff_context(hotel, other))).deputy_for == ()
