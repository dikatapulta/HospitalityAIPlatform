"""Палец вниз при включённых жалобах — дело (spec 0119 §2, §11 PR 1)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.feedback.tests.complaint_hotel import (
    ComplaintHotel,
    Severity,
    Source,
    State,
    cards,
    make_complaint_hotel,
    set_complaints,
)
from hospitality.modules.feedback.tests.conftest import feedback_cards, guest_request
from hospitality.modules.requests import api as requests_api
from hospitality.shared.tenancy import tenant_context

DOWN = feedback_api.FeedbackRating.DOWN


@pytest.fixture
async def hotel(canonical_database: None) -> ComplaintHotel:
    return await make_complaint_hotel()


async def _rate(hotel: ComplaintHotel, request_id: uuid.UUID) -> feedback_api.FeedbackRead:
    with tenant_context(hotel.tenant_id):
        return await feedback_api.rate_request(request_id, stay_id=hotel.base.stay_id, rating=DOWN)


async def _comment(
    hotel: ComplaintHotel, request_id: uuid.UUID, text: str
) -> feedback_api.FeedbackRead:
    with tenant_context(hotel.tenant_id):
        return await feedback_api.add_comment(request_id, stay_id=hotel.base.stay_id, comment=text)


async def _complaints(hotel: ComplaintHotel) -> list[feedback_api.ComplaintRead]:
    with tenant_context(hotel.tenant_id):
        found = [
            complaint
            for is_open in (True, False)
            for complaint in await feedback_api.list_complaints(
                by=hotel.manager, is_open=is_open, limit=10
            )
        ]
    return sorted(found, key=lambda complaint: complaint.number)


async def test_thumbs_down_opens_a_complaint_instead_of_the_card(hotel: ComplaintHotel) -> None:
    request = await guest_request(hotel.base)

    result = await _rate(hotel, request.id)
    again = await _rate(hotel, request.id)

    assert (result.passed_to_staff, again.passed_to_staff) == (True, True)
    assert await feedback_cards(hotel.base) == []
    [complaint] = await _complaints(hotel)
    assert (complaint.source, complaint.text, complaint.state) == (Source.RATING, None, State.NEW)
    assert (complaint.category_id, complaint.request_ids) == (
        hotel.base.housekeeping_id,
        (request.id,),
    )
    assert (complaint.room_number, complaint.stay_id) == ("512", hotel.base.stay_id)
    [card] = await cards(hotel)
    assert (card.category_id, card.is_urgent) == (hotel.service_id, False)


async def test_switched_off_complaints_keep_the_old_card(hotel: ComplaintHotel) -> None:
    await set_complaints(hotel.tenant_id, enabled=False)
    request = await guest_request(hotel.base)

    await _rate(hotel, request.id)

    [card] = await feedback_cards(hotel.base)
    assert card.summary.startswith("Гость недоволен заявкой #")
    assert await _complaints(hotel) == []


async def test_comment_joins_the_complaint_and_serious_words_raise_it(
    hotel: ComplaintHotel,
) -> None:
    request = await guest_request(hotel.base)
    await _rate(hotel, request.id)

    result = await _comment(hotel, request.id, "после уборки украли кольцо")

    assert result.passed_to_staff is True
    [complaint] = await _complaints(hotel)
    assert complaint.text == "после уборки украли кольцо"
    assert complaint.severity is Severity.SERIOUS
    assert (await cards(hotel))[-1].is_urgent is True


async def test_comment_after_the_complaint_was_closed_opens_another(hotel: ComplaintHotel) -> None:
    request = await guest_request(hotel.base)
    await _rate(hotel, request.id)
    [complaint] = await _complaints(hotel)
    with tenant_context(hotel.tenant_id):
        await feedback_api.resolve_complaint(
            complaint.id, measures="убрали", outcome="чисто", by=hotel.agent
        )

    await _comment(hotel, request.id, "пыль под кроватью")

    first, second = await _complaints(hotel)
    assert (first.text, second.text) == (None, "пыль под кроватью")
    assert second.request_ids == (request.id,)


async def test_comment_goes_to_the_old_card_made_before_switching_on(
    hotel: ComplaintHotel,
) -> None:
    await set_complaints(hotel.tenant_id, enabled=False)
    request = await guest_request(hotel.base)
    await _rate(hotel, request.id)
    await set_complaints(hotel.tenant_id)

    await _comment(hotel, request.id, "пыль под кроватью")

    [card] = await feedback_cards(hotel.base)
    assert "пыль под кроватью" in (card.details or "")
    assert await _complaints(hotel) == []


async def test_card_failure_is_not_passed_to_staff_and_the_comment_retries(
    hotel: ComplaintHotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = await guest_request(hotel.base)
    original = requests_api.open_complaint_card

    async def broken(*args: Any, **kwargs: Any) -> requests_api.ServiceRequestRead:
        raise RuntimeError

    monkeypatch.setattr(requests_api, "open_complaint_card", broken)
    assert (await _rate(hotel, request.id)).passed_to_staff is False
    monkeypatch.setattr(requests_api, "open_complaint_card", original)

    assert (await _comment(hotel, request.id, "пыль под кроватью")).passed_to_staff is True

    [complaint] = await _complaints(hotel)
    assert (complaint.text, complaint.card_created) == ("пыль под кроватью", True)
    assert len(await cards(hotel)) == 1
