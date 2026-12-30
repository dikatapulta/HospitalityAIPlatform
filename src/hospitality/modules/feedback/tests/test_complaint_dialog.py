"""Дело и диалог гостя (spec 0119 §3, §5, §6; #1939): кому диалог закрыт, вопрос после итога,
фото после жалобы, перевод."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.feedback.tests.complaint_hotel import (
    Cause,
    ComplaintHotel,
    Source,
    complain,
    make_complaint_hotel,
    set_complaints,
    update_row,
)
from hospitality.modules.requests import api as requests_api
from hospitality.platform.files import FilePurpose, store_upload
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png

Answer = feedback_api.ComplaintAnswer


@pytest.fixture
async def hotel(canonical_database: None) -> AsyncIterator[ComplaintHotel]:
    yield await make_complaint_hotel()


async def _hidden(hotel: ComplaintHotel, by: feedback_api.ComplaintStaff) -> set[uuid.UUID]:
    with tenant_context(hotel.tenant_id):
        return await feedback_api.hidden_conversation_ids(by=by)


async def _reception_id(hotel: ComplaintHotel) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        return next(c.id for c in await requests_api.list_categories() if c.key == "reception")


async def _resolve(hotel: ComplaintHotel, complaint_id: uuid.UUID) -> feedback_api.ComplaintRead:
    with tenant_context(hotel.tenant_id):
        return await feedback_api.resolve_complaint(
            complaint_id, measures="переселили", outcome="гость доволен", by=hotel.manager
        )


async def test_dialog_about_an_employee_or_reception_is_closed_to_reception(
    hotel: ComplaintHotel,
) -> None:
    noise, employee, desk = (uuid.uuid4() for _ in range(3))
    await complain(hotel, conversation_id=noise)
    await complain(hotel, conversation_id=employee, cause=Cause.EMPLOYEE)
    await complain(
        hotel, conversation_id=desk, cause=Cause.LONG_WAIT, category_id=await _reception_id(hotel)
    )

    assert await _hidden(hotel, hotel.reception) == {employee, desk}
    assert await _hidden(hotel, hotel.maid) == {employee, desk}
    assert await _hidden(hotel, hotel.agent) == set()
    assert await _hidden(hotel, hotel.manager) == set()
    # Выключили жалобы — диалог не открывается: дело и слова гостя на месте.
    await set_complaints(hotel.tenant_id, enabled=False)
    assert await _hidden(hotel, hotel.reception) == {employee, desk}


async def test_words_about_an_employee_hide_the_dialog_whatever_cause_the_case_has(
    hotel: ComplaintHotel,
) -> None:
    """Причина у дела одна: «украли» её держит, а «горничная нагрубила» дописано позже."""
    await complain(hotel, cause=Cause.LOSS, text="пропала сумка")
    assert await _hidden(hotel, hotel.reception) == set()
    case = await complain(hotel, cause=Cause.EMPLOYEE, text="горничная нагрубила")

    assert case.cause is Cause.LOSS
    assert await _hidden(hotel, hotel.reception) == {hotel.conversation_id}


async def test_manager_naming_the_employee_hides_the_dialog(hotel: ComplaintHotel) -> None:
    case = await complain(hotel)
    with tenant_context(hotel.tenant_id):
        await feedback_api.update_complaint(
            case.id, feedback_api.ComplaintUpdate(cause=Cause.EMPLOYEE), by=hotel.manager
        )

    assert await _hidden(hotel, hotel.reception) == {hotel.conversation_id}


async def test_question_is_asked_only_while_the_outcome_waits_for_an_answer(
    hotel: ComplaintHotel,
) -> None:
    case = await complain(hotel, language="kk")
    with tenant_context(hotel.tenant_id):
        assert await feedback_api.question_after_outcome(case.id) is None  # ещё открыто
    closed = await _resolve(hotel, case.id)
    with tenant_context(hotel.tenant_id):
        question = await feedback_api.question_after_outcome(case.id)
        waiting = await feedback_api.questions_awaiting_answer(
            [closed.card_request_id], stay_id=hotel.base.stay_id
        )
        foreign = await feedback_api.questions_awaiting_answer(
            [closed.card_request_id], stay_id=uuid.uuid4()
        )
        await feedback_api.record_guest_answer(case.id, Answer.RESOLVED, stay_id=hotel.base.stay_id)
        answered = await feedback_api.question_after_outcome(case.id)
        after = await feedback_api.questions_awaiting_answer(
            [closed.card_request_id], stay_id=hotel.base.stay_id
        )

    assert question is not None
    assert (question.number, question.language) == (case.number, "kk")
    assert question.conversation_id == hotel.conversation_id
    assert question.card_request_id == closed.card_request_id
    assert waiting == {closed.card_request_id: case.id}
    assert (foreign, answered, after) == ({}, None, {})


@pytest.mark.parametrize("source", [Source.QR_FORM, Source.STAFF])
async def test_form_and_staff_records_ask_nobody(hotel: ComplaintHotel, source: Source) -> None:
    data = feedback_api.ComplaintCreate(
        source=source, client_key="k", text="шумно", stay_id=hotel.base.stay_id
    )
    acting = hotel.agent.actor if source is Source.STAFF else None
    with tenant_context(hotel.tenant_id):
        case = await feedback_api.open_complaint(data, acting_user=acting)
    await _resolve(hotel, case.id)
    with tenant_context(hotel.tenant_id):
        assert await feedback_api.question_after_outcome(case.id) is None


async def test_cancelled_case_asks_nobody(hotel: ComplaintHotel) -> None:
    case = await complain(hotel)
    with tenant_context(hotel.tenant_id):
        closed = await feedback_api.cancel_complaint(
            case.id, feedback_api.ComplaintCancelReason.MISTAKE, by=hotel.manager
        )
        assert await feedback_api.question_after_outcome(case.id) is None
        assert (
            await feedback_api.questions_awaiting_answer(
                [closed.card_request_id], stay_id=hotel.base.stay_id
            )
            == {}
        )


async def test_not_resolved_without_a_card_keeps_the_buttons(
    hotel: ComplaintHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Людей позвать не вышло — гость жмёт «Нет» ещё раз, и карточка заводится."""
    case = await complain(hotel)
    closed = await _resolve(hotel, case.id)

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("requests blip")

    async def waiting() -> dict[uuid.UUID, uuid.UUID]:
        return await feedback_api.questions_awaiting_answer(
            [closed.card_request_id], stay_id=hotel.base.stay_id
        )

    with tenant_context(hotel.tenant_id):
        with monkeypatch.context() as patch:
            patch.setattr(requests_api, "open_complaint_card", broken)
            with pytest.raises(AppError) as error:
                await feedback_api.record_guest_answer(
                    case.id, Answer.NOT_RESOLVED, stay_id=hotel.base.stay_id
                )
        assert error.value.code == feedback_api.ERR_COMPLAINT_CARD_FAILED
        assert await waiting() == {closed.card_request_id: case.id}
        again = await feedback_api.record_guest_answer(
            case.id, Answer.NOT_RESOLVED, stay_id=hotel.base.stay_id
        )
        assert again.card_created
        assert await waiting() == {}


@pytest.mark.usefixtures("fake_file_storage")
async def test_open_case_takes_three_photos_and_only_while_fresh(hotel: ComplaintHotel) -> None:
    case = await complain(hotel)
    hour_ago = utc_now() - timedelta(hours=1)
    with tenant_context(hotel.tenant_id):
        files = [
            (await store_upload(FilePurpose.REQUEST_PHOTO, make_png(), "p.png")).id
            for _ in range(4)
        ]
        found = await feedback_api.complaint_for_photo(hotel.conversation_id, since=hour_ago)
        nobody = await feedback_api.complaint_for_photo(uuid.uuid4(), since=hour_ago)
        added = [await feedback_api.add_complaint_photos(case.id, [file_id]) for file_id in files]
        again = await feedback_api.add_complaint_photos(case.id, files[:1])
        known = await feedback_api.complaint_photo_ids(files)
        await update_row(case.id, updated_at=utc_now() - timedelta(hours=2))
        stale = await feedback_api.complaint_for_photo(hotel.conversation_id, since=hour_ago)
        await update_row(case.id, updated_at=utc_now())
    await _resolve(hotel, case.id)
    with tenant_context(hotel.tenant_id):
        closed = await feedback_api.complaint_for_photo(hotel.conversation_id, since=hour_ago)

    assert found is not None
    assert (found.complaint_id, found.number, found.request_ids) == (case.id, case.number, ())
    assert (nobody, stale, closed) == (None, None, None)
    assert (added, again) == ([1, 1, 1, 0], 0)
    assert known == set(files[:3])


async def test_translation_takes_the_bot_gist_and_dies_with_new_words(
    hotel: ComplaintHotel,
) -> None:
    case = await complain(hotel, text="It was so loud!!", gist="Noise at night", language="en")
    with tenant_context(hotel.tenant_id):
        source = await feedback_api.text_to_translate(case.id)
        assert source == "Noise at night"
        assert await feedback_api.save_translation(case.id, source=source, translation="Шум ночью")
        assert await feedback_api.text_to_translate(case.id) is None  # уже переведено
    await complain(hotel, text="And dirty", gist="Dirty towels", language="en")
    with tenant_context(hotel.tenant_id):
        late = await feedback_api.save_translation(case.id, source=source, translation="Шум ночью")
        fresh = await feedback_api.text_to_translate(case.id)
        read = await feedback_api.get_complaint(case.id, by=hotel.manager)

    assert late is False
    assert fresh == "Noise at night\nDirty towels"
    assert read.translation_ru is None


async def test_russian_words_and_staff_records_are_not_translated(hotel: ComplaintHotel) -> None:
    russian = await complain(hotel, gist="Шум ночью", language="ru")
    with tenant_context(hotel.tenant_id):
        staff = await feedback_api.open_complaint(
            feedback_api.ComplaintCreate(source=Source.STAFF, client_key="s", text="шумно"),
            acting_user=hotel.agent.actor,
        )
        assert await feedback_api.text_to_translate(russian.id) is None
        assert await feedback_api.text_to_translate(staff.id) is None
