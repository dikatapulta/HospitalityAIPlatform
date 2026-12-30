"""Кнопки «Сейчас всё хорошо?» после итога жалобы в веб-чате (spec 0119 §5; issue #1939).

Кнопки — под вопросом, пока ответа нет; ответ отеля — сообщение диалога; чужое дело — 404,
людей позвать не вышло — 503 и кнопки на месте; без сессии — 401.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response

from hospitality.app import create_app
from hospitality.channels.common.store import ensure_conversation
from hospitality.channels.telegram.complaint_question import ask_guest_after_outcome
from hospitality.channels.telegram.tests.conftest import RecordingSender
from hospitality.channels.web.feedback import widget
from hospitality.channels.web.router import SESSION_COOKIE
from hospitality.channels.web.tests.conftest import HOTEL_SLUG, ROOM, WebHotel
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import load_tenant_config, store_tenant_config
from hospitality.platform.config_schema import TenantConfig
from hospitality.platform.models import User
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context

BASE = f"/g/{HOTEL_SLUG}/{ROOM}"
QUESTION = "Мы занимались вашей жалобой №1. Сейчас всё хорошо?"


@dataclass(frozen=True)
class Stand:
    client: AsyncClient
    hotel: WebHotel
    conversation_id: uuid.UUID
    manager: feedback_api.ComplaintStaff

    async def asked_case(self, *, stay_id: uuid.UUID | None = None) -> uuid.UUID:
        """Дело закрыто, вопрос лёг в диалог гостя — подписчиком воркера."""
        sender = RecordingSender()
        with tenant_context(self.hotel.tenant_id):
            case = await feedback_api.open_complaint(
                feedback_api.ComplaintCreate(
                    source=feedback_api.ComplaintSource.GUEST_CHAT,
                    client_key=uuid.uuid4().hex,
                    text="шумно",
                    language="ru",
                    stay_id=stay_id or self.hotel.stay_id,
                    conversation_id=self.conversation_id,
                )
            )
            await feedback_api.resolve_complaint(
                case.id, measures="переселили", outcome="тихо", by=self.manager
            )
            await ask_guest_after_outcome(
                feedback_api.ComplaintResolved(complaint_id=case.id), sender=sender
            )
        assert sender.sent == []  # веб забирает строку сам
        return case.id

    async def messages(self) -> list[tuple[str, dict[str, Any] | None]]:
        response = await self.client.get(f"{BASE}/messages")
        assert response.status_code == 200, response.text
        return [(m["text"], m["feedback"]) for m in response.json()["messages"]]

    async def answer(self, complaint_id: uuid.UUID, answer: str) -> Response:
        return await self.client.post(
            f"{BASE}/complaint-answer",
            json={"complaint_id": str(complaint_id), "answer": answer},
        )


@pytest.fixture
async def stand(web_hotel: WebHotel) -> AsyncIterator[Stand]:
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, web_hotel.tenant_id)
        block = {"enabled": True, "service_key": "guest-relations"}
        await store_tenant_config(
            session,
            web_hotel.tenant_id,
            TenantConfig.model_validate({**config.model_dump(), "complaints": block}),
        )
        user = User(display_name="Менеджер")
        session.add(user)
        await session.flush()
        actor = StaffActor(user_id=user.id, display_name="Менеджер")
    with tenant_context(web_hotel.tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="guest-relations", name="Работа с гостями")
        )
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="https://test") as client:
        response = await client.post(f"{BASE}/session", json={"code": web_hotel.access_code})
        assert response.status_code == 200, response.text
        with tenant_context(web_hotel.tenant_id):
            token = client.cookies.get(SESSION_COOKIE, path=f"/g/{HOTEL_SLUG}")
            guest = await guests_api.resolve_session(token or "")
            assert guest is not None
            conversation_id = await ensure_conversation(
                "web", str(guest.guest_identity_id), guest_identity_id=guest.guest_identity_id
            )
        yield Stand(
            client,
            web_hotel,
            conversation_id,
            feedback_api.ComplaintStaff(actor=actor, is_manager=True),
        )


async def test_yes_is_recorded_once_and_answered_with_a_message(stand: Stand) -> None:
    complaint_id = await stand.asked_case()
    assert await stand.messages() == [(QUESTION, {"complaint_id": str(complaint_id)})]

    first = await stand.answer(complaint_id, "resolved")
    again = await stand.answer(complaint_id, "resolved")
    other = await stand.answer(complaint_id, "not_resolved")

    assert first.status_code == 200, first.text
    assert first.json()["text"] == "Спасибо, что сказали."
    assert again.json() == first.json()  # двойное касание — то же сообщение (P-8)
    assert (other.status_code, other.json()["error"]["code"]) == (409, "ERR-COMPLAINT-003")
    # Перезагрузка: кнопок нет, ответ отеля — в ленте.
    assert await stand.messages() == [(QUESTION, None), ("Спасибо, что сказали.", None)]


async def test_no_reopens_the_case(stand: Stand) -> None:
    complaint_id = await stand.asked_case()
    response = await stand.answer(complaint_id, "not_resolved")
    with tenant_context(stand.hotel.tenant_id):
        case = await feedback_api.get_complaint(complaint_id, by=stand.manager)

    assert response.json()["text"] == "Передали ответственному, что вопрос не решён."
    assert (case.state, case.card_created) == (feedback_api.ComplaintState.NEW, True)
    assert (await stand.messages())[0] == (QUESTION, None)


async def test_buttons_stay_when_nobody_was_called(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    complaint_id = await stand.asked_case()

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("requests blip")

    with monkeypatch.context() as patch:
        patch.setattr(requests_api, "open_complaint_card", broken)
        failed = await stand.answer(complaint_id, "not_resolved")
    kept = await stand.messages()
    repeated = await stand.answer(complaint_id, "not_resolved")

    assert (failed.status_code, failed.json()["error"]["code"]) == (503, "ERR-COMPLAINT-006")
    assert kept == [(QUESTION, {"complaint_id": str(complaint_id)})]
    assert repeated.status_code == 200


async def test_only_the_guest_of_the_case_answers(stand: Stand) -> None:
    complaint_id = await stand.asked_case()
    with tenant_context(stand.hotel.tenant_id):
        foreign = await feedback_api.open_complaint(
            feedback_api.ComplaintCreate(
                source=feedback_api.ComplaintSource.GUEST_CHAT,
                client_key="foreign",
                text="грязно",
                stay_id=uuid.uuid4(),
                conversation_id=uuid.uuid4(),
            )
        )
        await feedback_api.resolve_complaint(
            foreign.id, measures="убрали", outcome="чисто", by=stand.manager
        )

    assert (await stand.answer(foreign.id, "resolved")).status_code == 404
    assert (await stand.answer(complaint_id, "no_answer")).status_code == 422
    stand.client.cookies.clear()
    assert (await stand.answer(complaint_id, "resolved")).status_code == 401


async def test_broken_questions_drop_buttons_not_the_history(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    await stand.asked_case()

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("feedback blip")

    monkeypatch.setattr(
        "hospitality.channels.web.feedback.states.feedback_api.questions_awaiting_answer", broken
    )
    assert await stand.messages() == [(QUESTION, None)]


def test_widget_carries_the_buttons_in_three_languages() -> None:
    script = widget.SCRIPT.decode()
    for label in ("Да, всё хорошо", "Жоқ, шешілмеді", "No, not resolved"):
        assert label in script
    assert "/complaint-answer" in script
