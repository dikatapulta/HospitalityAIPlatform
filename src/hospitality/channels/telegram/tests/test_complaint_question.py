"""Вопрос гостю после итога жалобы и ответ кнопкой в Telegram (spec 0119 §5; issue #1939)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest

from hospitality.channels.base import MessageKind, NormalizedMessage, ReplyTo
from hospitality.channels.common import complaint_question as common
from hospitality.channels.common.store import ensure_conversation, record_request_origin
from hospitality.channels.telegram.complaint_question import (
    ask_guest_after_outcome,
    handle_answer_button,
)
from hospitality.channels.telegram.tests.conftest import RecordingSender, bind_chat
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.models import User
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

CHAT = "559"
Source = feedback_api.ComplaintSource
Answer = feedback_api.ComplaintAnswer


@dataclass(frozen=True)
class Stand:
    conversation_id: uuid.UUID
    stay_id: uuid.UUID
    manager: feedback_api.ComplaintStaff
    sender: RecordingSender

    async def closed_case(self, **fields: Any) -> feedback_api.ComplaintRead:
        data = {
            "source": Source.GUEST_CHAT,
            "client_key": uuid.uuid4().hex,
            "text": "шумно",
            "language": "ru",
            "stay_id": self.stay_id,
            "conversation_id": self.conversation_id,
            **fields,
        }
        case = await feedback_api.open_complaint(feedback_api.ComplaintCreate(**data))
        return await feedback_api.resolve_complaint(
            case.id, measures="переселили", outcome="тихо", by=self.manager
        )

    async def ask(self, complaint_id: uuid.UUID) -> None:
        await ask_guest_after_outcome(
            feedback_api.ComplaintResolved(complaint_id=complaint_id), sender=self.sender
        )

    async def press(self, data: str, *, stay_id: uuid.UUID | None) -> bool:
        return await handle_answer_button(
            self.conversation_id,
            NormalizedMessage(
                channel="telegram",
                chat_id=CHAT,
                kind=MessageKind.CALLBACK,
                text=data,
                raw_text=data,
                external_message_id="77",
                idempotency_key=uuid.uuid4().hex,
                callback_id="cb",
                reply_to=ReplyTo(external_message_id="m1"),
                actor_language="ru",
            ),
            stay_id=stay_id,
            sender=self.sender,
            correlation_id="test",
        )


@pytest.fixture
async def stand(demo_tenant: uuid.UUID) -> AsyncIterator[Stand]:
    async with platform_session_scope() as session:
        user = User(display_name="Менеджер")
        session.add(user)
        await session.flush()
        actor = StaffActor(user_id=user.id, display_name="Менеджер")
        await store_tenant_config(
            session,
            demo_tenant,
            TenantConfig.model_validate(
                {
                    "schema_version": 1,
                    "profile": {"city": "Almaty", "country_code": "KZ"},
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "complaints": {"enabled": True, "service_key": "guest-relations"},
                }
            ),
        )
    with tenant_context(demo_tenant):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="guest-relations", name="Работа с гостями")
        )
        yield Stand(
            conversation_id=await ensure_conversation("telegram", CHAT),
            stay_id=await bind_chat(CHAT, room="305"),
            manager=feedback_api.ComplaintStaff(actor=actor, is_manager=True),
            sender=RecordingSender(),
        )


def _buttons(markup: dict[str, Any] | None) -> dict[str, str]:
    assert markup is not None
    return {row[0]["text"]: row[0]["callback_data"] for row in markup["inline_keyboard"]}


async def test_question_comes_once_with_two_buttons(stand: Stand) -> None:
    case = await stand.closed_case()
    await stand.ask(case.id)
    await stand.ask(case.id)  # повтор доставки события

    [(chat_id, text)] = stand.sender.sent
    assert (chat_id, text) == (CHAT, "Мы занимались вашей жалобой №1. Сейчас всё хорошо?")
    buttons = _buttons(stand.sender.markups[0])
    assert list(buttons) == ["Да, всё хорошо", "Нет, не решено"]
    assert all(len(data.encode()) <= 64 for data in buttons.values())


async def test_no_reopens_the_case_and_the_next_outcome_asks_again(stand: Stand) -> None:
    case = await stand.closed_case()
    await stand.ask(case.id)
    no = _buttons(stand.sender.markups[0])["Нет, не решено"]

    assert await stand.press(no, stay_id=stand.stay_id)
    reopened = await feedback_api.get_complaint(case.id, by=stand.manager)
    assert await stand.press(no, stay_id=stand.stay_id)  # второе касание
    await feedback_api.resolve_complaint(case.id, outcome="теперь тихо", by=stand.manager)
    await stand.ask(case.id)

    assert reopened.state is feedback_api.ComplaintState.NEW
    assert [text for _, text in stand.sender.sent[1:]] == [
        "Передали ответственному, что вопрос не решён.",
        "Передали ответственному, что вопрос не решён.",
        "Мы занимались вашей жалобой №1. Сейчас всё хорошо?",
    ]
    assert stand.sender.keyboard_edits[0] == (CHAT, "m1", None)


async def test_foreign_late_and_unknown_buttons_change_nothing(stand: Stand) -> None:
    """Чужое проживание, выехавший гость и второй, другой ответ — «уже получен»; прочие кнопки
    чата (согласие) обрабатывает прежняя ветка."""
    case = await stand.closed_case()
    await stand.ask(case.id)
    buttons = _buttons(stand.sender.markups[0])

    assert await stand.press(buttons["Нет, не решено"], stay_id=uuid.uuid4())
    assert await stand.press(buttons["Нет, не решено"], stay_id=None)
    untouched = await feedback_api.get_complaint(case.id, by=stand.manager)
    assert await stand.press(buttons["Да, всё хорошо"], stay_id=stand.stay_id)
    assert await stand.press(buttons["Нет, не решено"], stay_id=stand.stay_id)
    final = await feedback_api.get_complaint(case.id, by=stand.manager)

    assert untouched.guest_answer is None
    assert final.guest_answer is Answer.RESOLVED
    late = "Ответ на этот вопрос уже получен. Если нужна помощь, напишите."
    assert [text for _, text in stand.sender.sent[1:]] == [
        late,
        late,
        "Спасибо, что сказали.",
        late,
    ]
    for data in ("consent:v1", "cmp:garbage:yes", f"cmp:{case.id}:maybe", ""):
        assert not await stand.press(data, stay_id=stand.stay_id)


async def test_answer_without_a_card_is_not_called_passed(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await stand.closed_case()
    await stand.ask(case.id)

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("requests blip")

    monkeypatch.setattr(requests_api, "open_complaint_card", broken)
    await stand.press(_buttons(stand.sender.markups[0])["Нет, не решено"], stay_id=stand.stay_id)

    text = stand.sender.sent[-1][1]
    assert "Передали" not in text
    assert "Позвоните на ресепшен" in text


async def test_busy_answer_is_not_called_passed(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Места записи заняты: ответ не записан, и гость это не принимает за «передали»."""
    case = await stand.closed_case()
    await stand.ask(case.id)

    async def busy(*_args: object, **_kwargs: object) -> None:
        raise AppError(code=feedback_api.ERR_FEEDBACK_BUSY, message="busy", status_code=503)

    monkeypatch.setattr(feedback_api, "record_guest_answer", busy)
    await stand.press(_buttons(stand.sender.markups[0])["Нет, не решено"], stay_id=stand.stay_id)

    text = stand.sender.sent[-1][1]
    assert "Передали" not in text
    assert "Позвоните на ресепшен" in text


async def test_thumbs_down_case_asks_in_the_dialog_of_the_rated_request(stand: Stand) -> None:
    category = (await requests_api.list_categories())[0]
    rated = await requests_api.create_request(
        requests_api.ServiceRequestCreate(
            category_id=category.id,
            origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
            summary="полотенца",
        )
    )
    await record_request_origin(rated.id, stand.conversation_id)
    case = await stand.closed_case(
        source=Source.RATING, conversation_id=None, request_id=rated.id, language="kk"
    )
    await stand.ask(case.id)

    [(chat_id, text)] = stand.sender.sent
    assert (chat_id, text) == (CHAT, common.question_text(case.number, "kk"))


async def test_nobody_is_asked_when_the_guest_left_or_has_no_buttons(stand: Stand) -> None:
    whatsapp = await stand.closed_case(
        conversation_id=await ensure_conversation("whatsapp", "wa-1")
    )
    no_dialog = await stand.closed_case(conversation_id=uuid.uuid4())
    left = await stand.closed_case()
    await stand.ask(whatsapp.id)
    await stand.ask(no_dialog.id)
    await guests_api.check_out(stand.stay_id)
    await stand.ask(left.id)

    assert stand.sender.sent == []


def test_texts_cover_unknown_languages() -> None:
    assert common.question_text(3, "zh") == common.question_text(3, "en")
    assert common.question_text(3, None).count("№3") == 2
    labels = [label for _, label in common.answer_buttons(uuid.uuid4(), None)]
    assert labels == ["Иә · Да · Yes", "Жоқ · Нет · No"]
