"""Сотрудник ведёт дело, гость отвечает (spec 0119 §3, §4, §11 PR 1)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.feedback.tests.complaint_hotel import (
    Cause,
    ComplaintHotel,
    Severity,
    State,
    cards,
    complain,
    event_payloads,
    make_complaint_hotel,
    set_complaints,
    update_row,
)
from hospitality.modules.feedback.tests.conftest import expect_code, guest_request
from hospitality.modules.requests import api as requests_api
from hospitality.platform.models import StaffAction, StaffActionLog
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context

Answer = feedback_api.ComplaintAnswer
Update = feedback_api.ComplaintUpdate
Status = requests_api.RequestStatus


@pytest.fixture
async def hotel(canonical_database: None) -> ComplaintHotel:
    return await make_complaint_hotel()


async def _resolve(
    hotel: ComplaintHotel, complaint_id: uuid.UUID, **fields: Any
) -> feedback_api.ComplaintRead:
    given = {"measures": "поговорили с соседями", "outcome": "тихо", "by": hotel.agent, **fields}
    with tenant_context(hotel.tenant_id):
        return await feedback_api.resolve_complaint(complaint_id, **given)


async def _answer(
    hotel: ComplaintHotel, complaint_id: uuid.UUID, answer: Answer, **who: Any
) -> feedback_api.ComplaintRead:
    with tenant_context(hotel.tenant_id):
        return await feedback_api.record_guest_answer(
            complaint_id, answer, **(who or {"stay_id": hotel.base.stay_id})
        )


async def test_only_the_service_and_the_manager_read_and_work(hotel: ComplaintHotel) -> None:
    """Ресепшен видит заявки всех служб, а дело — нет; отказ неотличим от «нет такого»."""
    complaint = await complain(hotel)
    code = feedback_api.ERR_COMPLAINT_NOT_FOUND
    with tenant_context(hotel.tenant_id):
        for outsider in (hotel.reception, hotel.maid):
            for call in (
                feedback_api.get_complaint(complaint.id, by=outsider),
                feedback_api.list_complaints(by=outsider, is_open=True, limit=10),
                feedback_api.take_complaint(complaint.id, by=outsider),
                feedback_api.update_complaint(complaint.id, Update(measures="x"), by=outsider),
                feedback_api.resolve_complaint(
                    complaint.id, measures="x", outcome="x", by=outsider
                ),
                feedback_api.cancel_complaint(
                    complaint.id, feedback_api.ComplaintCancelReason.MISTAKE, by=outsider
                ),
                feedback_api.record_guest_answer(complaint.id, Answer.NO_ANSWER, by=outsider),
                feedback_api.month_report(start=utc_now(), end=utc_now(), by=outsider),
            ):
                await expect_code(code, call)
        await expect_code(code, feedback_api.get_complaint(uuid.uuid4(), by=hotel.manager))
        for reader in (hotel.agent, hotel.manager):
            assert (await feedback_api.get_complaint(complaint.id, by=reader)).id == complaint.id
            assert len(await feedback_api.list_complaints(by=reader, is_open=True, limit=10)) == 1


async def test_another_hotel_does_not_see_the_complaint(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)
    other = await make_complaint_hotel("other-complaint-hotel")

    with tenant_context(other.tenant_id):
        assert await feedback_api.list_complaints(by=other.manager, is_open=True, limit=10) == []
        for call in (
            feedback_api.get_complaint(complaint.id, by=other.manager),
            feedback_api.take_complaint(complaint.id, by=other.agent),
            feedback_api.record_guest_answer(
                complaint.id, Answer.RESOLVED, stay_id=hotel.base.stay_id
            ),
        ):
            await expect_code(feedback_api.ERR_COMPLAINT_NOT_FOUND, call)
        assert await feedback_api.clear_expired_texts(utc_now() + timedelta(days=1)) == 0


async def test_take_moves_the_card_once(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)

    with tenant_context(hotel.tenant_id):
        taken = await feedback_api.take_complaint(complaint.id, by=hotel.agent)
        await expect_code(
            feedback_api.ERR_COMPLAINT_NOT_APPLICABLE,
            feedback_api.take_complaint(complaint.id, by=hotel.manager),
        )

    assert (taken.state, taken.taken_by) == (State.IN_PROGRESS, "Дана")
    assert taken.taken_at is not None
    [card] = await cards(hotel)
    assert card.status is Status.IN_PROGRESS


async def test_resolve_needs_measures_and_outcome(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)

    for fields in ({"measures": None}, {"measures": " "}, {"outcome": "  "}):
        await expect_code(
            feedback_api.ERR_COMPLAINT_NOT_APPLICABLE, _resolve(hotel, complaint.id, **fields)
        )

    [card] = await cards(hotel)
    assert card.status is Status.NEW
    assert await event_payloads(hotel, "complaint.resolved") == []


async def test_resolve_closes_the_unclaimed_card_and_asks_the_guest(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)
    with tenant_context(hotel.tenant_id):
        await feedback_api.update_complaint(
            complaint.id, Update(measures="звонили"), by=hotel.agent
        )

    resolved = await _resolve(hotel, complaint.id, measures=None)

    assert (resolved.state, resolved.measures, resolved.outcome) == (
        State.RESOLVED,
        "звонили",
        "тихо",
    )
    assert (resolved.taken_by, resolved.closed_by) == ("Дана", "Дана")
    assert resolved.taken_at is not None
    assert await event_payloads(hotel, "complaint.resolved") == [
        {"complaint_id": str(complaint.id)}
    ]
    await expect_code(feedback_api.ERR_COMPLAINT_NOT_APPLICABLE, _resolve(hotel, complaint.id))
    with tenant_context(hotel.tenant_id):
        assert await feedback_api.list_complaints(by=hotel.agent, is_open=True, limit=10) == []
        [closed] = await feedback_api.list_complaints(by=hotel.agent, is_open=False, limit=10)
    assert closed.id == complaint.id


async def test_resolve_repeat_finishes_what_the_first_one_did_not_write(
    hotel: ComplaintHotel,
) -> None:
    """Карточка закрылась, а запись дела упала: дело ещё «в работе», повтор доводит его."""
    complaint = await complain(hotel)
    await _resolve(hotel, complaint.id)
    with tenant_context(hotel.tenant_id):
        await update_row(complaint.id, closed_at=None, outcome=None, measures=None)
        half = await feedback_api.get_complaint(complaint.id, by=hotel.agent)
    assert half.state is State.IN_PROGRESS

    finished = await _resolve(hotel, complaint.id)

    assert (finished.state, finished.outcome) == (State.RESOLVED, "тихо")


async def test_measures_and_outcome_are_masked(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)

    resolved = await _resolve(
        hotel, complaint.id, measures="вернули на 4111 1111 1111 1111", outcome="4111111111111111"
    )

    assert "[card ****1111]" in (resolved.measures or "")
    assert "4111111111111111" not in (resolved.outcome or "")


@pytest.mark.parametrize(
    ("reason", "card_reason", "note"),
    [
        (
            feedback_api.ComplaintCancelReason.DUPLICATE,
            requests_api.CancelReason.DUPLICATE,
            None,
        ),
        (
            feedback_api.ComplaintCancelReason.MISTAKE,
            requests_api.CancelReason.OTHER,
            "Дело открыто по ошибке",
        ),
    ],
)
async def test_cancel_closes_the_card_without_asking_the_guest(
    hotel: ComplaintHotel,
    reason: feedback_api.ComplaintCancelReason,
    card_reason: requests_api.CancelReason,
    note: str | None,
) -> None:
    complaint = await complain(hotel)

    with tenant_context(hotel.tenant_id):
        cancelled = await feedback_api.cancel_complaint(complaint.id, reason, by=hotel.agent)

    assert cancelled.state is State.CANCELLED
    [card] = await cards(hotel)
    assert (card.status, card.cancel_reason, card.resolution_note) == (
        Status.CANCELLED,
        card_reason,
        note,
    )
    assert await event_payloads(hotel, "complaint.resolved") == []
    await expect_code(
        feedback_api.ERR_COMPLAINT_NOT_APPLICABLE, _answer(hotel, complaint.id, Answer.RESOLVED)
    )


async def test_human_raises_and_lowers_severity_with_a_journal_line(hotel: ComplaintHotel) -> None:
    """Подняли — новая срочная карточка: иначе менеджеру не прозвучит; понизили — прежняя."""
    complaint = await complain(hotel)
    with tenant_context(hotel.tenant_id):
        await feedback_api.take_complaint(complaint.id, by=hotel.agent)
        raised = await feedback_api.update_complaint(
            complaint.id, Update(severity=Severity.SERIOUS), by=hotel.agent
        )
        lowered = await feedback_api.update_complaint(
            complaint.id, Update(severity=Severity.NORMAL), by=hotel.manager
        )
        async with session_scope() as session:
            lines = (
                await session.scalars(
                    select(StaffActionLog)
                    .where(StaffActionLog.action == StaffAction.COMPLAINT_SEVERITY_CHANGED)
                    .order_by(StaffActionLog.occurred_at)
                )
            ).all()

    old, new = await cards(hotel)
    assert (old.status, new.status, new.is_urgent) == (Status.CANCELLED, Status.NEW, True)
    assert (raised.severity, raised.state) == (Severity.SERIOUS, State.NEW)
    assert (lowered.severity, lowered.card_request_id) == (Severity.NORMAL, new.id)
    assert [line.actor_user_id for line in lines] == [
        hotel.agent.actor.user_id,
        hotel.manager.actor.user_id,
    ]
    assert [line.request_id for line in lines] == [old.id, new.id]


async def test_serious_cause_raises_severity_unless_the_human_says_otherwise(
    hotel: ComplaintHotel,
) -> None:
    first = await complain(hotel, conversation_id=None)
    second = await complain(hotel, conversation_id=None)

    with tenant_context(hotel.tenant_id):
        raised = await feedback_api.update_complaint(
            first.id, Update(cause=Cause.LOSS), by=hotel.agent
        )
        kept = await feedback_api.update_complaint(
            second.id, Update(cause=Cause.LOSS, severity=Severity.NORMAL), by=hotel.agent
        )

    assert (raised.severity, kept.severity) == (Severity.SERIOUS, Severity.NORMAL)


async def test_update_changes_only_what_is_given(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel, category_id=hotel.base.housekeeping_id)
    with tenant_context(hotel.tenant_id):
        kept = await feedback_api.update_complaint(
            complaint.id, Update(measures="звонили"), by=hotel.agent
        )
        cleared = await feedback_api.update_complaint(
            complaint.id, Update(category_id=None), by=hotel.agent
        )
        await expect_code(
            requests_api.ERR_REQUESTS_CATEGORY_NOT_FOUND,
            feedback_api.update_complaint(
                complaint.id, Update(category_id=uuid.uuid4()), by=hotel.agent
            ),
        )
    await _resolve(hotel, complaint.id)
    with tenant_context(hotel.tenant_id):
        await expect_code(
            feedback_api.ERR_COMPLAINT_NOT_APPLICABLE,
            feedback_api.update_complaint(complaint.id, Update(measures="x"), by=hotel.agent),
        )

    assert (kept.category_id, kept.measures) == (hotel.base.housekeeping_id, "звонили")
    assert (cleared.category_id, cleared.measures) == (None, "звонили")
    assert len(await cards(hotel)) == 1


async def test_not_resolved_reopens_with_a_new_urgent_card(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)
    await _resolve(hotel, complaint.id)

    reopened = await _answer(hotel, complaint.id, Answer.NOT_RESOLVED)
    again = await _answer(hotel, complaint.id, Answer.NOT_RESOLVED)

    assert (reopened.state, reopened.guest_answer) == (State.NEW, Answer.NOT_RESOLVED)
    assert (reopened.closed_at, reopened.outcome) == (None, None)
    assert again.card_request_id == reopened.card_request_id
    done, urgent = await cards(hotel)
    assert (done.status, urgent.status, urgent.is_urgent) == (Status.DONE, Status.NEW, True)
    # Старый итог не закрывает дело снова, а новый — спрашивает гостя ещё раз.
    resolved = await _resolve(hotel, complaint.id, measures=None, outcome="переселили")
    assert (resolved.state, resolved.guest_answer) == (State.RESOLVED, None)
    assert len(await event_payloads(hotel, "complaint.resolved")) == 2


async def test_answer_is_accepted_once_and_after_the_outcome(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)
    code = feedback_api.ERR_COMPLAINT_NOT_APPLICABLE
    await expect_code(code, _answer(hotel, complaint.id, Answer.RESOLVED))
    await _resolve(hotel, complaint.id)

    silent = await _answer(hotel, complaint.id, Answer.NO_ANSWER, by=hotel.agent)
    answered = await _answer(hotel, complaint.id, Answer.RESOLVED)
    await _answer(hotel, complaint.id, Answer.RESOLVED)

    assert (silent.guest_answer, answered.guest_answer) == (Answer.NO_ANSWER, Answer.RESOLVED)
    assert answered.answered_at is not None
    await expect_code(code, _answer(hotel, complaint.id, Answer.NOT_RESOLVED))
    assert len(await cards(hotel)) == 1


async def test_answer_comes_from_the_own_stay_or_from_staff(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)
    await _resolve(hotel, complaint.id)

    await expect_code(
        feedback_api.ERR_COMPLAINT_NOT_FOUND,
        _answer(hotel, complaint.id, Answer.RESOLVED, stay_id=uuid.uuid4()),
    )
    with pytest.raises(ValueError, match="guest stay or from staff"):
        await _answer(hotel, complaint.id, Answer.NO_ANSWER)
    with pytest.raises(ValueError, match="guest stay or from staff"):
        await _answer(
            hotel, complaint.id, Answer.RESOLVED, stay_id=hotel.base.stay_id, by=hotel.agent
        )


async def test_open_complaints_are_worked_after_switching_off(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)
    await set_complaints(hotel.tenant_id, enabled=False)

    assert (await _resolve(hotel, complaint.id)).state is State.RESOLVED


async def test_parallel_resolve_closes_once(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)

    results = await asyncio.gather(
        *(_resolve(hotel, complaint.id) for _ in range(3)), return_exceptions=True
    )

    assert sum(isinstance(result, feedback_api.ComplaintRead) for result in results) == 1
    assert len(await event_payloads(hotel, "complaint.resolved")) == 1


async def test_link_request_is_idempotent(hotel: ComplaintHotel) -> None:
    complaint = await complain(hotel)
    repair = await guest_request(hotel.base, status=Status.NEW)

    with tenant_context(hotel.tenant_id):
        for _ in range(2):
            await feedback_api.link_request(complaint.id, repair.id)
        await expect_code(
            requests_api.ERR_REQUESTS_REQUEST_NOT_FOUND,
            feedback_api.link_request(complaint.id, uuid.uuid4()),
        )
        read = await feedback_api.get_complaint(complaint.id, by=hotel.agent)

    assert read.request_ids == (repair.id,)
