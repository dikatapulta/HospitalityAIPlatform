"""Карточка жалобы: очередь её не двигает, дело — двигает (spec 0119 §3, #1937)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable

import pytest

from hospitality.modules.requests.api import (
    ERR_REQUESTS_COMPLAINT_CARD,
    ActingUser,
    CancelReason,
    RequestStatus,
    ServiceRequestCreate,
    ServiceRequestOrigin,
    ServiceRequestRead,
    can_reopen,
    change_request_status,
    complete_with_remainder,
    create_request,
    direct_request,
    get_request,
    list_requests,
    move_complaint_card,
    open_complaint_card,
    reopen_request,
    transfer_request,
)
from hospitality.modules.requests.tests.conftest import make_acting_user, make_category
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Tenants = tuple[uuid.UUID, uuid.UUID]


async def _card(
    category_id: uuid.UUID, *, card_id: uuid.UUID | None = None, replaces: uuid.UUID | None = None
) -> ServiceRequestRead:
    return await open_complaint_card(
        card_id or uuid.uuid4(),
        category_id=category_id,
        complaint_number=14,
        room_number="305",
        is_urgent=replaces is not None,
        replaces=replaces,
    )


async def _expect_rejected(call: Awaitable[object]) -> None:
    with pytest.raises(AppError) as error:
        await call
    assert (error.value.code, error.value.status_code) == (ERR_REQUESTS_COMPLAINT_CARD, 409)


async def test_every_queue_action_is_rejected(two_tenants: Tenants) -> None:
    tenant_a, _ = two_tenants
    category = await make_category(tenant_a, key="guest-relations")
    other = await make_category(tenant_a)
    actor = await make_acting_user("Дана")

    with tenant_context(tenant_a):
        card = await _card(category.id)
        actions: list[Callable[[], Awaitable[object]]] = [
            lambda: change_request_status(card.id, RequestStatus.IN_PROGRESS, acting_user=actor),
            lambda: change_request_status(card.id, RequestStatus.CANCELLED),
            lambda: transfer_request(card.id, other.id, acting_user=actor),
            lambda: direct_request(
                card.id, to_user_id=actor.user_id, to_display_name="Дана", acting_user=actor
            ),
        ]
        for action in actions:
            await _expect_rejected(action())
        assert (await get_request(card.id)).status is RequestStatus.NEW

        await move_complaint_card(card.id, RequestStatus.IN_PROGRESS, acting_user=actor)
        await _expect_rejected(change_request_status(card.id, RequestStatus.DONE))
        await _expect_rejected(change_request_status(card.id, RequestStatus.NEW))
        await _expect_rejected(complete_with_remainder(card.id, resolution_note="не всё"))
        done = await move_complaint_card(card.id, RequestStatus.DONE, acting_user=actor)
        await _expect_rejected(reopen_request(card.id, acting_user=actor))
        assert (await list_requests(limit=10, offset=0)).total == 1

    assert (done.claimed_by_display_name, done.closed_by_display_name) == ("Дана", "Дана")
    assert not can_reopen(done, has_remainder=False)


async def test_a_card_without_a_complaint_is_not_created(two_tenants: Tenants) -> None:
    """Публичная дверь и форма кабинета: такую карточку было бы нечем закрыть."""
    tenant_a, _ = two_tenants
    category = await make_category(tenant_a)
    data = ServiceRequestCreate(
        category_id=category.id, origin=ServiceRequestOrigin.COMPLAINT, summary="жалоба"
    )

    with tenant_context(tenant_a):
        await _expect_rejected(create_request(data))


async def test_complaint_door_does_not_move_ordinary_requests(two_tenants: Tenants) -> None:
    tenant_a, _ = two_tenants
    category = await make_category(tenant_a)
    actor: ActingUser = await make_acting_user("Дана")
    with tenant_context(tenant_a):
        request = await create_request(
            ServiceRequestCreate(
                category_id=category.id, origin=ServiceRequestOrigin.GUEST_CHAT, summary="кран"
            )
        )
        with pytest.raises(ValueError, match="not a complaint card"):
            await move_complaint_card(request.id, RequestStatus.IN_PROGRESS, acting_user=actor)


async def test_replacement_is_atomic_and_idempotent(two_tenants: Tenants) -> None:
    """Новая срочная карточка снимает прежнюю той же транзакцией; повтор — та же карточка."""
    tenant_a, _ = two_tenants
    category = await make_category(tenant_a)
    new_id = uuid.uuid4()
    with tenant_context(tenant_a):
        old = await _card(category.id)
        first = await _card(category.id, card_id=new_id, replaces=old.id)
        again = await _card(category.id, card_id=new_id, replaces=old.id)
        replaced = await get_request(old.id)
        total = (await list_requests(limit=10, offset=0)).total

    assert first.id == again.id == new_id
    assert (first.is_urgent, first.summary) == (True, "Жалоба №14 — откройте дело")
    assert (replaced.status, replaced.cancel_reason) == (
        RequestStatus.CANCELLED,
        CancelReason.DUPLICATE,
    )
    assert total == 2


async def test_parallel_cards_get_different_daily_numbers(two_tenants: Tenants) -> None:
    tenant_a, _ = two_tenants
    category = await make_category(tenant_a)
    with tenant_context(tenant_a):
        opened = await asyncio.gather(*(_card(category.id) for _ in range(4)))

    assert sorted(card.daily_number or 0 for card in opened) == [1, 2, 3, 4]
