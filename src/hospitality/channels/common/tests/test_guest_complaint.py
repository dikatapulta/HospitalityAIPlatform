"""Жалоба гостя в общем ходе канала (spec 0119 §5, §11 «PR 3»; issue #1939).

Сквозной путь на настоящем оркестраторе: сообщение → дело с проживанием и диалогом → «да» на
заявку → заявка при деле; не завелась карточка — эскалация, а не «передал»; фото гостя — к
делу, и дальше только в заявку этого дела.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest

from hospitality.ai.gateway.api import MockTurn, ScriptedLlmProvider, ToolCall
from hospitality.channels.common.guest_photo import (
    PhotoOutcome,
    insert_inbound_photo,
    receive_guest_photo,
)
from hospitality.channels.common.guest_turn import no_staff_reply, run_guest_turn
from hospitality.channels.common.store import ensure_conversation, load_pending_action
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.files import FilePurpose, store_upload
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis
from tests.test_file_content import make_png

pytestmark = pytest.mark.usefixtures("service_requests_enabled", "fake_file_storage")

SORRY = "Мне очень жаль. Я передал жалобу ответственному за гостей."
QUESTION = "Оформить заявку на уборку номера 305?"
MANAGER = feedback_api.ComplaintStaff(
    actor=StaffActor(user_id=uuid.uuid4(), display_name="Менеджер"), is_manager=True
)


@dataclass(frozen=True)
class Guest:
    tenant_id: uuid.UUID
    conversation_id: uuid.UUID
    stay_id: uuid.UUID

    async def say(self, text: str, *calls: ToolCall) -> list[str]:
        """Реплики отеля на сообщение, где модель сделала `calls`."""
        replies: list[str] = []

        async def reply(answer: str) -> None:
            replies.append(answer)

        await run_guest_turn(
            self.conversation_id,
            text,
            uuid.uuid4(),
            external_id="guest-1",
            rate_limit_key=str(self.stay_id),
            reply=reply,
            provider=ScriptedLlmProvider([MockTurn(tool_calls=list(calls))]),
            verified_room_number="305",
            verified_stay_id=self.stay_id,
        )
        return replies

    async def photo(self) -> uuid.UUID:
        stored = await store_upload(FilePurpose.REQUEST_PHOTO, make_png(), "p.png")
        key = uuid.uuid4()
        await insert_inbound_photo(
            self.conversation_id,
            stored.id,
            idempotency_key=f"web:photo:{key}",
            external_message_id=str(key),
            correlation_id="test",
        )
        return stored.id

    async def cases(self) -> list[feedback_api.ComplaintRead]:
        return await feedback_api.list_complaints(by=MANAGER, is_open=True, limit=10)


@pytest.fixture
async def guest(demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Guest]:
    fake_redis = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_redis)
    with tenant_context(demo_tenant):
        for key in ("housekeeping", "reception", "guest-relations"):
            await requests_api.create_category(
                requests_api.RequestCategoryCreate(key=key, name=key)
            )
        conversation_id = await ensure_conversation("web", "guest-1")
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            demo_tenant,
            TenantConfig.model_validate(
                {
                    "schema_version": 1,
                    "profile": {"city": "Almaty", "country_code": "KZ"},
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "escalation_category_key": "reception",
                    "complaints": {
                        "enabled": True,
                        "chat_enabled": True,
                        "service_key": "guest-relations",
                    },
                }
            ),
        )
    with tenant_context(demo_tenant):
        yield Guest(demo_tenant, conversation_id, uuid.uuid4())


def _complaint(**arguments: Any) -> ToolCall:
    return ToolCall(
        id="toolu_complaint",
        name="register_complaint",
        arguments={
            "guest_language": "ru",
            "gist": "Грязно",
            "cause": "cleanliness",
            "reply_to_guest": SORRY,
            **arguments,
        },
    )


def _request(summary: str = "уборка") -> ToolCall:
    return ToolCall(
        id="toolu_request",
        name="create_service_request",
        arguments={
            "guest_language": "ru",
            "category_key": "housekeeping",
            "summary": summary,
            "confirmation_question": QUESTION,
        },
    )


_YES = ToolCall(
    id="toolu_yes",
    name="resolve_confirmation",
    arguments={"decision": "confirm", "reply": "Передал."},
)


async def _photos_of_requests() -> dict[str, list[uuid.UUID]]:
    page = await requests_api.list_requests(limit=20, offset=0)
    photos = await requests_api.list_request_photo_ids([request.id for request in page.items])
    return {request.summary: photos.get(request.id, []) for request in page.items}


async def test_case_keeps_the_stay_the_dialog_and_the_confirmed_request(guest: Guest) -> None:
    said = await guest.say("в номере грязно, ужас", _complaint(), _request())
    pending = await load_pending_action(guest.conversation_id)
    done = await guest.say("да", _YES)
    [case] = await guest.cases()

    assert said == [f"{SORRY}\n\n{QUESTION}"]
    assert pending is not None
    assert pending["complaint_id"] == str(case.id)
    assert done == ["Передал."]
    assert (case.stay_id, case.conversation_id) == (guest.stay_id, guest.conversation_id)
    [linked] = await requests_api.list_requests_by_ids(case.request_ids)
    assert linked.summary == "уборка"


async def test_second_message_goes_to_the_same_case(guest: Guest) -> None:
    await guest.say("шумно", _complaint(cause="noise", gist="Шум"))
    await guest.say("и опять шумно!", _complaint(cause="noise", gist="Снова шум"))
    [case] = await guest.cases()

    assert case.text == "шумно\nи опять шумно!"
    assert case.gist == "Шум\nСнова шум"


async def test_case_without_a_card_calls_a_person_instead_of_promising(
    guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой карточки: гость не слышит «передал», а обращение уходит обычной эскалацией."""

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("requests blip")

    monkeypatch.setattr(requests_api, "open_complaint_card", broken)
    [reply] = await guest.say("в номере грязно, ужас", _complaint())
    page = await requests_api.list_requests(limit=10, offset=0)

    assert SORRY not in reply
    assert "подключу сотрудника" in reply
    [card] = page.items
    assert card.origin is requests_api.ServiceRequestOrigin.ESCALATION
    assert "в номере грязно, ужас" in card.summary


async def test_nobody_to_call_leads_the_guest_to_reception(
    guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Не завелись ни карточка дела, ни эскалация — человека не обещаем (spec 0051)."""

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("requests blip")

    monkeypatch.setattr(requests_api, "open_complaint_card", broken)
    monkeypatch.setattr(requests_api, "create_request", broken)

    assert await guest.say("ужас!", _complaint()) == [no_staff_reply(None, None)]


async def test_photo_before_the_complaint_goes_to_the_case_and_its_request(guest: Guest) -> None:
    file_id = await guest.photo()
    await guest.say("грязно", _complaint(), _request())
    await guest.say("да", _YES)
    [case] = await guest.cases()

    assert case.photo_file_ids == (file_id,)
    assert (await _photos_of_requests())["уборка"] == [file_id]


async def test_photo_of_the_complaint_never_reaches_the_next_request(guest: Guest) -> None:
    """Карточку заявки видят все, а жалобу — нет: фото грубого сотрудника не уйдёт вместе с
    просьбой о полотенцах."""
    await guest.say("горничная нагрубила", _complaint(cause="employee"))
    file_id = await guest.photo()
    reply = await receive_guest_photo(
        guest.conversation_id, file_id, language="ru", correlation_id="test"
    )
    await guest.say("принесите полотенца", _request("полотенца"))
    await guest.say("да", _YES)
    [case] = await guest.cases()

    assert reply.outcome is PhotoOutcome.COMPLAINT
    assert (
        reply.text
        == f"Фото приложили к жалобе №{case.number} — его увидит ответственный сотрудник."
    )
    assert case.photo_file_ids == (file_id,)
    assert (await _photos_of_requests())["полотенца"] == []


async def test_photo_of_the_complaint_does_not_reach_the_earlier_request(guest: Guest) -> None:
    """Полотенца просили раньше жалобы — фото уже о ней, хоть заявка ещё свежая."""
    await guest.say("принесите полотенца", _request("полотенца"))
    await guest.say("да", _YES)
    await guest.say("горничная нагрубила", _complaint(cause="employee"))
    file_id = await guest.photo()
    reply = await receive_guest_photo(
        guest.conversation_id, file_id, language="kk", correlation_id="test"
    )
    [case] = await guest.cases()

    assert reply.outcome is PhotoOutcome.COMPLAINT
    assert case.photo_file_ids == (file_id,)
    assert (await _photos_of_requests())["полотенца"] == []


async def test_photo_follows_what_the_guest_asked_last(guest: Guest) -> None:
    """После жалобы гость попросил о другом: фото — к той просьбе, до «да» и после, а не к делу."""
    await guest.say("шумно", _complaint(cause="noise"))
    await guest.say("кран течёт", _request("кран"))
    waiting = await guest.photo()
    before = await receive_guest_photo(
        guest.conversation_id, waiting, language="ru", correlation_id="test"
    )
    await guest.say("да", _YES)
    file_id = await guest.photo()
    after = await receive_guest_photo(
        guest.conversation_id, file_id, language="ru", correlation_id="test"
    )
    [case] = await guest.cases()

    assert before.outcome is PhotoOutcome.AWAITING_CONFIRMATION
    assert after.outcome is PhotoOutcome.ATTACHED
    assert (await _photos_of_requests())["кран"] == [waiting, file_id]
    assert case.photo_file_ids == ()


async def test_fourth_photo_is_refused_in_words(guest: Guest) -> None:
    await guest.say("грязно", _complaint())
    outcomes = [
        (
            await receive_guest_photo(
                guest.conversation_id, await guest.photo(), language="en", correlation_id="test"
            )
        ).outcome
        for _ in range(4)
    ]

    assert outcomes == [PhotoOutcome.COMPLAINT] * 3 + [PhotoOutcome.COMPLAINT_FULL]
