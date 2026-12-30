"""Чтения для кабинета и «гость просит подойти» (spec 0119 §3, §7, #1938)."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.feedback.tests.complaint_hotel import (
    Cause,
    ComplaintHotel,
    Severity,
    State,
    cards,
    complain,
    make_complaint_hotel,
    set_complaints,
    update_row,
)
from hospitality.modules.requests import api as requests_api
from hospitality.platform.files import FilePurpose, store_upload
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.shared.tenancy import tenant_context
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png


@pytest.fixture
async def hotel(canonical_database: None) -> ComplaintHotel:
    return await make_complaint_hotel()


async def test_card_says_the_guest_asks_to_come(hotel: ComplaintHotel) -> None:
    """Просьба — в тексте карточки: его читают и те, кому дело закрыто, и чат службы."""
    plain = await complain(hotel, conversation_id=None)
    asked = await complain(hotel, conversation_id=None, wants_person=True)

    first, second = await cards(hotel)
    assert (plain.wants_person, first.summary) == (False, "Жалоба №1 — откройте дело")
    assert (asked.wants_person, second.summary) == (True, "Жалоба №2 — гость просит подойти")
    assert second.is_urgent and second.details is None
    assert asked.severity is Severity.NORMAL


async def test_later_ask_replaces_the_card_and_the_outcome_answers_it(
    hotel: ComplaintHotel,
) -> None:
    case = await complain(hotel)
    with tenant_context(hotel.tenant_id):
        await feedback_api.take_complaint(case.id, by=hotel.agent)
    again = await complain(hotel, text="позовите человека", wants_person=True)
    assert (again.id, again.state, again.wants_person) == (case.id, State.NEW, True)
    assert [card.summary for card in await cards(hotel)] == [
        "Жалоба №1 — откройте дело",
        "Жалоба №1 — гость просит подойти",
    ]

    with tenant_context(hotel.tenant_id):
        closed = await feedback_api.resolve_complaint(
            case.id, measures="подошли", outcome="помирились", by=hotel.agent
        )
        assert not closed.wants_person
        reopened = await feedback_api.record_guest_answer(
            case.id, feedback_api.ComplaintAnswer.NOT_RESOLVED, by=hotel.agent
        )
    assert not reopened.wants_person
    assert (await cards(hotel))[-1].summary == "Жалоба №1 — откройте дело"


async def test_ask_survives_a_failed_card(
    hotel: ComplaintHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Карточка дозаводится позже и всё ещё говорит, что гость ждёт человека."""
    key = uuid.uuid4().hex

    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("queue is down")

    with monkeypatch.context() as patch:
        patch.setattr(requests_api, "open_complaint_card", broken)
        with pytest.raises(AppError):
            await complain(hotel, client_key=key, wants_person=True)
    assert await cards(hotel) == []
    await complain(hotel, client_key=key)
    (card,) = await cards(hotel)
    assert card.is_urgent and card.summary.endswith("гость просит подойти")


async def test_card_refs_give_the_case_only_to_its_readers(hotel: ComplaintHotel) -> None:
    case = await complain(hotel, wants_person=True)
    ids = [case.card_request_id, uuid.uuid4()]
    with tenant_context(hotel.tenant_id):
        for by in (hotel.agent, hotel.manager, hotel.reception, hotel.maid):
            refs = await feedback_api.complaints_of_cards(ids, by=by)
            assert list(refs) == [case.card_request_id]
            ref = refs[case.card_request_id]
            can_read = by in (hotel.agent, hotel.manager)
            assert ref.complaint_id == (case.id if can_read else None)
            assert (ref.number, ref.wants_person) == (1, True)
            # Ни слов гостя, ни причины — в схеме их нет.
            assert set(type(ref).model_fields) == {"number", "wants_person", "complaint_id"}
        assert await feedback_api.complaints_of_cards([], by=hotel.agent) == {}


async def test_photo_is_read_through_its_case_only(
    hotel: ComplaintHotel, fake_file_storage: FileStoragePort
) -> None:
    with tenant_context(hotel.tenant_id):
        mine, loose = [
            (await store_upload(FilePurpose.REQUEST_PHOTO, make_png(), "a.png")).id
            for _ in range(2)
        ]
    case = await complain(hotel, conversation_id=None, photo_file_ids=(mine,))
    other = await complain(hotel, conversation_id=None)
    neighbour = await make_complaint_hotel("neighbour-hotel")

    async def read(
        tenant: ComplaintHotel,
        complaint_id: uuid.UUID,
        file_id: uuid.UUID,
        by: feedback_api.ComplaintStaff,
    ) -> str:
        with tenant_context(tenant.tenant_id):
            try:
                await feedback_api.read_complaint_photo(complaint_id, file_id, by=by)
            except AppError as error:
                return error.code
        return "ok"

    hidden = feedback_api.ERR_COMPLAINT_NOT_FOUND
    assert await read(hotel, case.id, mine, hotel.agent) == "ok"
    assert await read(hotel, case.id, mine, hotel.manager) == "ok"
    assert await read(hotel, case.id, mine, hotel.reception) == hidden
    assert await read(hotel, case.id, mine, hotel.maid) == hidden
    assert await read(hotel, case.id, loose, hotel.agent) == hidden
    assert await read(hotel, other.id, mine, hotel.agent) == hidden
    assert await read(neighbour, case.id, mine, neighbour.manager) == hidden


async def test_day_count_counts_cases_without_cancelled(hotel: ComplaintHotel) -> None:
    now = utc_now()
    window = {"start": now - timedelta(hours=1), "end": now + timedelta(hours=1)}
    with tenant_context(hotel.tenant_id):
        assert (await feedback_api.count_complaints(**window)).is_empty

    raised = await complain(hotel, conversation_id=None)
    solved = await complain(hotel, conversation_id=None, cause=Cause.FOOD)
    mistaken = await complain(hotel, conversation_id=None)
    old = await complain(hotel, conversation_id=None)
    with tenant_context(hotel.tenant_id):
        await feedback_api.update_complaint(
            raised.id, feedback_api.ComplaintUpdate(severity=Severity.SERIOUS), by=hotel.agent
        )
        await feedback_api.resolve_complaint(
            solved.id, measures="заменили", outcome="доволен", by=hotel.agent
        )
        await feedback_api.cancel_complaint(
            mistaken.id, feedback_api.ComplaintCancelReason.MISTAKE, by=hotel.agent
        )
        await update_row(old.id, created_at=now - timedelta(days=3))
        count = await feedback_api.count_complaints(**window)
        # Выключили жалобы — открытые дела остались, и сводка о них не молчит.
        await set_complaints(hotel.tenant_id, enabled=False)
        assert await feedback_api.count_complaints(**window) == count
    assert len(await cards(hotel)) == 5  # у ставшей серьёзной карточек две, а дело одно
    assert (count.opened, count.open_now, count.is_empty) == (2, 2, False)
