"""Дело о жалобе заводится и дописывается (spec 0119 §4, §11 PR 1)."""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.feedback.tests.complaint_hotel import (
    Cause,
    ComplaintHotel,
    Severity,
    Source,
    State,
    cards,
    complain,
    event_payloads,
    make_complaint_hotel,
    set_complaints,
)
from hospitality.modules.feedback.tests.conftest import expect_code
from hospitality.modules.requests import api as requests_api
from hospitality.platform.files import FilePurpose, store_upload
from hospitality.shared.tenancy import tenant_context
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png

NEW = requests_api.RequestStatus.NEW


@pytest.fixture
async def hotel(canonical_database: None) -> ComplaintHotel:
    return await make_complaint_hotel()


async def _take(hotel: ComplaintHotel, complaint_id: uuid.UUID) -> None:
    with tenant_context(hotel.tenant_id):
        await feedback_api.take_complaint(complaint_id, by=hotel.agent)


async def test_complaint_opens_a_neutral_card(
    hotel: ComplaintHotel, caplog: pytest.LogCaptureFixture
) -> None:
    """Карточка, событие и лог — без слов гостя и причины: их видят ресепшен и чат службы."""
    complaint = await complain(hotel, text="LEAKMARKER rude", gist="GISTMARKER rude")

    assert (complaint.number, complaint.state) == (1, State.NEW)
    assert (complaint.text, complaint.severity) == ("LEAKMARKER rude", Severity.NORMAL)
    [card] = await cards(hotel)
    assert card.id == complaint.card_request_id
    assert (card.summary, card.details) == ("Жалоба №1 — откройте дело", None)
    assert (card.category_id, card.room_number) == (hotel.service_id, "512")
    assert (card.is_urgent, card.stay_id, card.guest_language) == (False, None, None)
    [payload] = await event_payloads(hotel, "complaint.opened")
    assert set(payload) & {"text", "gist", "cause", "room_number"} == set()
    assert payload["complaint_id"] == str(complaint.id)
    created = str(await event_payloads(hotel, "request.created"))
    assert "MARKER" not in created
    assert "complaint_opened" in caplog.text
    assert "MARKER" not in caplog.text


async def test_numbers_are_consecutive_and_per_hotel(hotel: ComplaintHotel) -> None:
    other = await make_complaint_hotel("other-complaint-hotel")

    first = await complain(hotel, conversation_id=None)
    second = await complain(hotel, conversation_id=None)
    foreign = await complain(other, conversation_id=None)

    assert [first.number, second.number, foreign.number] == [1, 2, 1]


async def test_parallel_complaints_get_different_numbers(hotel: ComplaintHotel) -> None:
    opened = await asyncio.gather(*(complain(hotel, conversation_id=None) for _ in range(4)))

    assert sorted(complaint.number for complaint in opened) == [1, 2, 3, 4]


async def test_repeat_of_a_key_is_the_same_complaint(hotel: ComplaintHotel) -> None:
    first = await complain(hotel, client_key="msg-1")
    again = await complain(hotel, client_key="msg-1")
    parallel = await asyncio.gather(*(complain(hotel, client_key="msg-1") for _ in range(3)))

    assert {again.id, *(complaint.id for complaint in parallel)} == {first.id}
    assert again.text == first.text
    assert len(await cards(hotel)) == 1
    assert len(await event_payloads(hotel, "complaint.opened")) == 1


async def test_card_failure_keeps_the_words_and_repeat_calls_staff(
    hotel: ComplaintHotel, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """`repeat-without-card` (ревью PR #1936): дело записалось, карточка нет — вызывающий
    получает 006, а повтор ключа дозаводит карточку и только тогда отвечает «есть»."""
    original = requests_api.open_complaint_card

    async def broken(*args: Any, **kwargs: Any) -> requests_api.ServiceRequestRead:
        raise RuntimeError("LEAKMARKER parameters")

    monkeypatch.setattr(requests_api, "open_complaint_card", broken)
    for _ in range(2):
        await expect_code(
            feedback_api.ERR_COMPLAINT_CARD_FAILED, complain(hotel, client_key="msg-1")
        )
    assert await cards(hotel) == []
    with tenant_context(hotel.tenant_id):
        [waiting] = await feedback_api.list_complaints(by=hotel.agent, is_open=True, limit=10)
    assert (waiting.state, waiting.card_created) == (State.NEW, False)
    assert waiting.text == "всю ночь шумели соседи"
    assert "complaint_card_failed" in caplog.text
    assert "LEAKMARKER" not in caplog.text

    monkeypatch.setattr(requests_api, "open_complaint_card", original)
    repeated = await complain(hotel, client_key="msg-1")

    assert (repeated.id, repeated.card_created) == (waiting.id, True)
    [card] = await cards(hotel)
    assert card.id == repeated.card_request_id


async def test_missing_service_is_a_card_failure(hotel: ComplaintHotel) -> None:
    await set_complaints(hotel.tenant_id, service_key="nobody")

    await expect_code(feedback_api.ERR_COMPLAINT_CARD_FAILED, complain(hotel))


async def test_second_message_is_appended_to_the_unclaimed_card(hotel: ComplaintHotel) -> None:
    first = await complain(hotel, client_key="msg-1")
    second = await complain(hotel, client_key="msg-2", text="и музыка играла")
    again = await complain(hotel, client_key="msg-2", text="и музыка играла")

    assert second.id == again.id == first.id
    assert again.text == "всю ночь шумели соседи\nи музыка играла"
    [card] = await cards(hotel)
    assert (card.is_urgent, card.guest_reminder_count) == (False, 0)
    assert len(await event_payloads(hotel, "complaint.opened")) == 2


async def test_second_message_after_take_reminds_the_card(hotel: ComplaintHotel) -> None:
    first = await complain(hotel)
    await _take(hotel, first.id)

    await complain(hotel, text="всё ещё шумят")
    second = await complain(hotel, text="и опять")

    [card] = await cards(hotel)
    assert (second.state, card.guest_reminder_count) == (State.IN_PROGRESS, 2)


async def test_closed_complaint_is_not_continued(hotel: ComplaintHotel) -> None:
    first = await complain(hotel)
    with tenant_context(hotel.tenant_id):
        await feedback_api.resolve_complaint(
            first.id, measures="поговорили", outcome="тихо", by=hotel.agent
        )

    second = await complain(hotel, text="снова шумят")

    assert second.id != first.id
    assert second.text == "снова шумят"


@pytest.mark.parametrize("taken", [False, True])
async def test_heavier_second_message_gets_a_new_urgent_card(
    hotel: ComplaintHotel, taken: bool
) -> None:
    """`severity-raise` (ревью PR #1936): «шумно», потом «украли кошелёк» — менеджеру
    звучит сразу, а в очереди по-прежнему одна карточка дела."""
    first = await complain(hotel)
    if taken:
        await _take(hotel, first.id)

    raised = await complain(hotel, text="у меня украли кошелёк", cause=Cause.LOSS)

    assert (raised.id, raised.severity, raised.cause) == (first.id, Severity.SERIOUS, Cause.LOSS)
    assert raised.state is State.NEW
    old, new = await cards(hotel)
    assert (old.id, old.status, old.cancel_reason) == (
        first.card_request_id,
        requests_api.RequestStatus.CANCELLED,
        requests_api.CancelReason.DUPLICATE,
    )
    assert (new.id, new.status, new.is_urgent) == (raised.card_request_id, NEW, True)
    assert new.summary == "Жалоба №1 — откройте дело"


@pytest.mark.parametrize(
    "urgent", [{"text": "ребёнок обжёгся"}, {"text": "позовите человека", "wants_person": True}]
)
async def test_urgent_message_is_not_held_by_a_taken_card(
    hotel: ComplaintHotel, urgent: dict[str, Any]
) -> None:
    """Срочная невзятая карточка и так звонит — вторая не нужна; взятая молчит, и новое
    срочное сообщение зовёт людей заново (довод spec 0039 §2.5)."""
    first = await complain(hotel, text="украли кошелёк", cause=Cause.LOSS)
    await complain(hotel, **urgent)
    assert len(await cards(hotel)) == 1
    await _take(hotel, first.id)

    again = await complain(hotel, **urgent)

    old, new = await cards(hotel)
    assert (old.status, new.status, new.is_urgent) == (
        requests_api.RequestStatus.CANCELLED,
        NEW,
        True,
    )
    assert (again.id, again.state, again.cause) == (first.id, State.NEW, Cause.LOSS)


async def test_raise_survives_a_card_failure(
    hotel: ComplaintHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Новая карточка не завелась — прежняя остаётся в очереди, повтор её заменяет."""
    await complain(hotel)
    original = requests_api.open_complaint_card

    async def broken(*args: Any, **kwargs: Any) -> requests_api.ServiceRequestRead:
        raise RuntimeError

    monkeypatch.setattr(requests_api, "open_complaint_card", broken)
    stolen = {"client_key": "msg-2", "text": "украли кошелёк", "cause": Cause.LOSS}
    await expect_code(feedback_api.ERR_COMPLAINT_CARD_FAILED, complain(hotel, **stolen))
    [old] = await cards(hotel)
    assert old.status is NEW

    monkeypatch.setattr(requests_api, "open_complaint_card", original)
    await complain(hotel, **stolen)

    old, new = await cards(hotel)
    assert (old.status, new.is_urgent) == (requests_api.RequestStatus.CANCELLED, True)


@pytest.mark.parametrize(
    ("fields", "severity"),
    [
        ({"cause": Cause.LOSS, "text": "нет моего зонта"}, Severity.SERIOUS),
        ({"text": "обжёгся чайником"}, Severity.SERIOUS),
        ({"text": None, "gist": "guest was burned: food poisoning"}, Severity.SERIOUS),
        ({"is_serious": True}, Severity.SERIOUS),
        ({"wants_person": True}, Severity.NORMAL),
    ],
)
async def test_serious_or_wanting_a_person_is_urgent_at_once(
    hotel: ComplaintHotel, fields: dict[str, Any], severity: Severity
) -> None:
    complaint = await complain(hotel, **fields)

    [card] = await cards(hotel)
    assert (complaint.severity, card.is_urgent) == (severity, True)


async def test_model_does_not_lower_severity(hotel: ComplaintHotel) -> None:
    await complain(hotel, cause=Cause.HEALTH)

    later = await complain(hotel, text="и полотенца серые", cause=Cause.CLEANLINESS)

    assert (later.severity, later.cause) == (Severity.SERIOUS, Cause.HEALTH)
    assert len(await cards(hotel)) == 1


async def test_card_numbers_are_masked(hotel: ComplaintHotel) -> None:
    complaint = await complain(
        hotel, text="списали дважды с 4111 1111 1111 1111", gist="карта 4111111111111111"
    )

    assert "4111 1111" not in (complaint.text or "")
    assert "[card ****1111]" in (complaint.text or "")
    assert "4111111111111111" not in (complaint.gist or "")


async def test_switched_off_refuses_new_but_continues_open(hotel: ComplaintHotel) -> None:
    first = await complain(hotel)
    await set_complaints(hotel.tenant_id, enabled=False)

    continued = await complain(hotel, text="и музыка")

    assert continued.id == first.id
    await expect_code(
        feedback_api.ERR_COMPLAINT_DISABLED, complain(hotel, conversation_id=uuid.uuid4())
    )


async def test_staff_records_a_complaint_and_cannot_read_it(hotel: ComplaintHotel) -> None:
    data = feedback_api.ComplaintCreate(
        source=Source.STAFF, client_key="staff-1", text="гость 512 жалуется на шум"
    )
    with tenant_context(hotel.tenant_id):
        complaint = await feedback_api.open_complaint(data, acting_user=hotel.maid.actor)
        await expect_code(
            feedback_api.ERR_COMPLAINT_NOT_FOUND,
            feedback_api.get_complaint(complaint.id, by=hotel.maid),
        )
        with pytest.raises(ValueError, match="acting_user"):
            await feedback_api.open_complaint(data.model_copy(update={"client_key": "staff-2"}))

    assert complaint.created_by_display_name == "Горничная"


async def test_only_a_rating_may_have_no_words(hotel: ComplaintHotel) -> None:
    with pytest.raises(ValueError, match="words"):
        await complain(hotel, text="   ", gist=None)


async def test_unknown_service_does_not_lose_the_complaint(hotel: ComplaintHotel) -> None:
    known = await complain(hotel, category_id=hotel.base.housekeeping_id, conversation_id=None)
    unknown = await complain(hotel, category_id=uuid.uuid4(), conversation_id=None)

    assert known.category_id == hotel.base.housekeeping_id
    assert unknown.category_id is None


@pytest.mark.usefixtures("fake_file_storage")
async def test_photos_stay_with_the_complaint_up_to_three(hotel: ComplaintHotel) -> None:
    png = make_png()
    with tenant_context(hotel.tenant_id):
        photos = [
            (await store_upload(FilePurpose.REQUEST_PHOTO, png, f"{i}.png")).id for i in range(4)
        ]
        menu = (await store_upload(FilePurpose.MENU_PHOTO, png, "menu.png")).id
    other = await make_complaint_hotel("other-complaint-hotel")
    foreign = await complain(other, photo_file_ids=photos[:1])
    first = await complain(hotel, photo_file_ids=[photos[0], menu])

    second = await complain(hotel, text="ещё фото", photo_file_ids=photos[1:4])

    assert foreign.photo_file_ids == ()
    assert first.photo_file_ids == (photos[0],)
    assert len(second.photo_file_ids) == feedback_api.MAX_COMPLAINT_PHOTOS
    with tenant_context(hotel.tenant_id):
        assert await requests_api.list_request_photo_ids([second.card_request_id]) == {}
