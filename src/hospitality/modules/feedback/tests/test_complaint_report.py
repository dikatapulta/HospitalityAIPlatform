"""Отчёт месяца и сроки данных дела (spec 0119 §7, §9, §11)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.feedback.tests.complaint_hotel import (
    Cause,
    ComplaintHotel,
    Severity,
    State,
    complain,
    make_complaint_hotel,
    update_row,
)
from hospitality.modules.feedback.tests.conftest import guest_request
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context

Answer = feedback_api.ComplaintAnswer


@pytest.fixture
async def hotel(canonical_database: None) -> ComplaintHotel:
    return await make_complaint_hotel()


async def test_month_report_counts_pairs_repeats_and_medians(hotel: ComplaintHotel) -> None:
    now = utc_now()
    housekeeping = hotel.base.housekeeping_id
    dirty = [
        await complain(
            hotel, conversation_id=None, cause=Cause.CLEANLINESS, category_id=housekeeping
        )
        for _ in range(3)
    ]
    noisy = [await complain(hotel, conversation_id=None) for _ in range(2)]
    lost = await complain(hotel, conversation_id=None, cause=Cause.LOSS)
    duplicate = await complain(hotel, conversation_id=None)
    old = await complain(hotel, conversation_id=None)
    with tenant_context(hotel.tenant_id):
        await feedback_api.cancel_complaint(
            duplicate.id, feedback_api.ComplaintCancelReason.DUPLICATE, by=hotel.agent
        )
        for complaint in dirty[:2]:
            await feedback_api.resolve_complaint(
                complaint.id, measures="убрали", outcome="чисто", by=hotel.agent
            )
        await feedback_api.record_guest_answer(
            dirty[0].id, Answer.RESOLVED, stay_id=hotel.base.stay_id
        )
        start = now - timedelta(days=1)
        for complaint, minutes in ((dirty[0], 10), (dirty[1], 30)):
            await update_row(
                complaint.id,
                created_at=start,
                taken_at=start + timedelta(minutes=minutes),
                closed_at=start + timedelta(minutes=2 * minutes),
            )
        await update_row(old.id, created_at=now - timedelta(days=40))

        report = await feedback_api.month_report(
            start=now - timedelta(days=30), end=now + timedelta(days=1), by=hotel.manager
        )

    assert (report.total, report.serious) == (6, 1)
    assert [(row.category_id, row.cause, row.total, row.is_repeat) for row in report.rows] == [
        (housekeeping, Cause.CLEANLINESS, 3, True),
        (None, Cause.NOISE, 2, False),
        (None, Cause.LOSS, 1, False),
    ]
    assert [ref.number for ref in report.rows[0].complaints] == [c.number for c in dirty]
    assert [ref.number for ref in report.rows[1].complaints] == [c.number for c in noisy]
    assert report.rows[2].complaints[0].id == lost.id
    # Состояние — у карточки; слов гостя, мер и итога в строке отчёта нет.
    assert [ref.state for ref in report.rows[0].complaints] == [
        State.RESOLVED,
        State.RESOLVED,
        State.NEW,
    ]
    fields = set(feedback_api.ComplaintRef.model_fields)
    assert not fields & {"text", "gist", "translation_ru", "measures", "outcome"}
    assert (report.take_median_seconds, report.close_median_seconds) == (20 * 60, 40 * 60)
    assert report.answers == {Answer.RESOLVED: 1, Answer.NOT_RESOLVED: 0, Answer.NO_ANSWER: 0}


async def test_expired_texts_are_cleared_and_the_report_fields_stay(hotel: ComplaintHotel) -> None:
    repair = await guest_request(hotel.base)
    old = await complain(
        hotel, gist="шум", cause=Cause.LOSS, category_id=hotel.base.housekeeping_id
    )
    fresh = await complain(hotel, conversation_id=None)
    cutoff = utc_now() - timedelta(days=90)
    with tenant_context(hotel.tenant_id):
        await feedback_api.link_request(old.id, repair.id)
        await feedback_api.resolve_complaint(
            old.id, measures="искали", outcome="нашли", by=hotel.agent
        )
        await update_row(old.id, created_at=cutoff - timedelta(days=1), translation_ru="шум")

        cleared = [await feedback_api.clear_expired_texts(cutoff) for _ in range(2)]

        after = await feedback_api.get_complaint(old.id, by=hotel.agent)
        untouched = await feedback_api.get_complaint(fresh.id, by=hotel.agent)

    assert cleared == [1, 0]
    texts = (after.text, after.gist, after.translation_ru, after.measures, after.outcome)
    assert (texts, after.stay_id, after.conversation_id) == ((None,) * 5, None, None)
    assert (after.state, after.cause, after.severity) == (
        State.RESOLVED,
        Cause.LOSS,
        Severity.SERIOUS,
    )
    assert (after.room_number, after.category_id) == ("512", hotel.base.housekeeping_id)
    assert (after.number, after.request_ids) == (old.number, (repair.id,))
    assert untouched.text == "всю ночь шумели соседи"


async def test_erased_staff_name_is_cleared(hotel: ComplaintHotel) -> None:
    with tenant_context(hotel.tenant_id):
        complaint = await feedback_api.open_complaint(
            feedback_api.ComplaintCreate(
                source=feedback_api.ComplaintSource.STAFF, client_key="k", text="шумно"
            ),
            acting_user=hotel.maid.actor,
        )
        user_ids = [hotel.maid.actor.user_id]
        cleared = [await feedback_api.clear_erased_staff_names(user_ids) for _ in range(2)]
        after = await feedback_api.get_complaint(complaint.id, by=hotel.agent)

    assert (cleared, after.created_by_display_name) == ([1, 0], None)
