"""Жалоба гостя в оркестраторе (spec 0119 §5, §11 «PR 3»; issue #1939).

Жалоба — сопутствующий вызов: у действия хода не выигрывает и сама не теряется. Человека
зовёт карточка дела, а не вторая карточка эскалации; не записалось дело — обычная эскалация;
к делу ложится только заявка этого же хода или его подтверждения. У отеля без жалоб модель
получает прежний промпт байт в байт и об инструменте не знает.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from hospitality.ai import action_execution, orchestrator
from hospitality.ai.escalation import EscalationReason
from hospitality.ai.evals import complaints as evals
from hospitality.ai.gateway.api import MockTurn, ScriptedLlmProvider, ToolCall
from hospitality.ai.orchestrator import OrchestratorTurn, TurnKind
from hospitality.ai.prompts import load_prompt
from hospitality.ai.system_prompt_blocks import COMPLAINTS_PROMPT_NAME
from hospitality.ai.tools import register_complaint
from hospitality.ai.tools.base import ActiveRequest, GuestMessage
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.staff_actions import StaffActor
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

SERVICE = "guest-relations"
SORRY = "Мне очень жаль. Я передал жалобу ответственному за гостей."
QUESTION = "Оформить заявку на уборку номера 305?"
MANAGER = feedback_api.ComplaintStaff(
    actor=StaffActor(user_id=uuid.uuid4(), display_name="Менеджер"), is_manager=True
)


@pytest.fixture
async def hotel(demo_tenant: uuid.UUID, service_requests_enabled: None) -> uuid.UUID:
    """Отель, где бот принимает жалобы: служба жалоб заведена, оба выключателя стоят."""
    with tenant_context(demo_tenant):
        for key, name in ((SERVICE, "Работа с гостями"), ("reception", "Ресепшен")):
            await requests_api.create_category(
                requests_api.RequestCategoryCreate(key=key, name=name)
            )
    await _configure(demo_tenant)
    return demo_tenant


async def _configure(tenant_id: uuid.UUID, **fields: Any) -> None:
    block = {"enabled": True, "chat_enabled": True, "service_key": SERVICE, **fields}
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig.model_validate(
                {
                    "schema_version": 1,
                    "profile": {"city": "Almaty", "country_code": "KZ"},
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "complaints": block,
                }
            ),
        )


def _complaint(reply: str | None = SORRY, **arguments: Any) -> ToolCall:
    data: dict[str, Any] = {
        "guest_language": "ru",
        "gist": "В номере грязно",
        "cause": "cleanliness",
        "about_service": "housekeeping",
        **arguments,
    }
    if reply is not None:
        data["reply_to_guest"] = reply
    return ToolCall(id="toolu_complaint", name=register_complaint.NAME, arguments=data)


def _cleaning(**arguments: Any) -> ToolCall:
    return ToolCall(
        id="toolu_cleaning",
        name="create_service_request",
        arguments={
            "guest_language": "ru",
            "category_key": "housekeeping",
            "summary": "уборка",
            "room_number": "305",
            "confirmation_question": QUESTION,
            **arguments,
        },
    )


def _staff_call(reply: str = "К вам подойдут.") -> ToolCall:
    return ToolCall(
        id="toolu_staff",
        name="escalate_to_staff",
        arguments={"summary": "гость зовёт менеджера", "reply_to_guest": reply},
    )


async def _turn(
    provider: ScriptedLlmProvider, text: str = "в номере грязно, это ужас!", **kwargs: Any
) -> OrchestratorTurn:
    message = kwargs.pop("guest_message", GuestMessage(uuid.uuid4(), uuid.uuid4(), text))
    return await orchestrator.handle_message(
        message=text,
        guest_message=message,
        verified_room_number="305",
        verified_stay_id=uuid.uuid4(),
        provider=provider,
        **kwargs,
    )


def _script(*calls: ToolCall, text: str = "") -> ScriptedLlmProvider:
    return ScriptedLlmProvider([MockTurn(text=text, tool_calls=list(calls))])


async def _cases() -> list[feedback_api.ComplaintRead]:
    return await feedback_api.list_complaints(by=MANAGER, is_open=True, limit=10)


@pytest.mark.parametrize("complaint_first", [True, False])
async def test_complaint_with_something_to_fix_gives_a_case_and_the_gate(
    hotel: uuid.UUID, complaint_first: bool
) -> None:
    """«Грязно, ужас!» — дело сразу, заявка на уборку — после «да» и ложится к делу."""
    calls = [_complaint(), _cleaning()]
    with tenant_context(hotel):
        first = await _turn(_script(*(calls if complaint_first else calls[::-1])))
        [case] = await _cases()
        assert first.pending_action is not None
        confirmed = await _turn(
            _script(
                ToolCall(
                    id="toolu_yes",
                    name="resolve_confirmation",
                    arguments={"decision": "confirm", "reply": "Передал."},
                )
            ),
            "да",
            pending_action=first.pending_action,
        )
        [linked] = await _cases()

    assert first.kind is TurnKind.AWAITING_CONFIRMATION
    assert first.reply_text == f"{SORRY}\n\n{QUESTION}"
    assert first.complaint_id == first.pending_action.complaint_id == case.id
    assert (case.text, case.gist) == ("в номере грязно, это ужас!", "В номере грязно")
    assert (case.cause, case.room_number, case.room_confirmed) == ("cleanliness", "305", True)
    assert (case.source, case.language, case.request_ids) == ("guest_chat", "ru", ())
    assert confirmed.kind is TurnKind.ACTION_DONE
    assert confirmed.complaint_id == case.id
    assert linked.request_ids == confirmed.created_request_ids != ()


async def test_later_request_is_not_linked(hotel: uuid.UUID) -> None:
    """«Принесите полотенца» следующим ходом — не починка того, на что жаловались."""
    message = GuestMessage(uuid.uuid4(), uuid.uuid4(), "ужасно шумно")
    with tenant_context(hotel):
        await _turn(_script(_complaint()), guest_message=message)
        later = await _turn(_script(_cleaning(is_urgent=True)), "потоп в ванной")
        [case] = await _cases()

    assert later.kind is TurnKind.ACTION_DONE
    assert (later.complaint_id, case.request_ids) == (None, ())


async def test_urgent_and_reminded_requests_of_the_turn_are_linked(hotel: uuid.UUID) -> None:
    with tenant_context(hotel):
        categories = await requests_api.list_categories()
        open_request = await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=next(c.id for c in categories if c.key == "engineering"),
                origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
                summary="кондиционер",
            )
        )
        remind = ToolCall(
            id="toolu_remind",
            name="remind_about_request",
            arguments={"request_id": str(open_request.id), "reply_to_guest": "Отметил."},
        )
        turn = await _turn(
            _script(remind, _complaint(), _cleaning(is_urgent=True)),
            active_requests=[
                ActiveRequest(id=open_request.id, status=open_request.status, summary="кондиционер")
            ],
        )
        [case] = await _cases()

    assert set(case.request_ids) == {open_request.id, *turn.created_request_ids}
    assert turn.reply_text.startswith(f"{SORRY}\n\nОтметил.")


async def test_guest_asking_for_a_person_gets_one_urgent_card(hotel: uuid.UUID) -> None:
    """`escalate_to_staff` рядом с жалобой второй карточки не заводит — ни у службы жалоб, ни у
    ресепшена, которому слова гостя о нём же читать незачем."""
    with tenant_context(hotel):
        turn = await _turn(_script(_staff_call(), _complaint()))
        page = await requests_api.list_requests(limit=10, offset=0)
        [case] = await _cases()

    assert (turn.kind, turn.escalation) == (TurnKind.REPLY, None)
    assert turn.reply_text == f"{SORRY}\n\nК вам подойдут."
    [card] = page.items
    assert (card.origin, card.is_urgent) == ("complaint", True)
    assert case.wants_person is True


async def test_unrecorded_complaint_is_an_escalation_not_a_promise(
    hotel: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Карточка дела не завелась — «передал жалобу» гость не услышит; срочная заявка того же
    хода создана, вопроса об обычной нет: на «да» ответить было бы нечему."""

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise AppError(code="ERR-COMPLAINT-006", message="no card", status_code=503)

    monkeypatch.setattr(feedback_api, "open_complaint", broken)
    urgent = _cleaning(is_urgent=True, summary="потоп")
    with tenant_context(hotel):
        turn = await _turn(_script(_complaint(), _cleaning(), urgent))

    assert turn.kind is TurnKind.NEEDS_HUMAN
    assert turn.reply_text == action_execution._ESCALATION_TEXT
    assert turn.escalation is not None
    assert turn.escalation.reason is EscalationReason.TOOL_EXECUTION_FAILED
    assert turn.escalation.error_code == "ERR-COMPLAINT-006"
    assert turn.escalation.action_summary == "В номере грязно"
    assert len(turn.created_request_ids) == 1
    assert (turn.pending_action, turn.complaint_id) == (None, None)


async def test_two_calls_are_one_case_with_the_heavier_cause(hotel: uuid.UUID) -> None:
    """«Украли, и горничная нагрубила» двумя вызовами: одно дело, причина — серьёзная, а слова о
    сотруднике всё равно закрывают диалог ресепшену."""
    message = GuestMessage(uuid.uuid4(), uuid.uuid4(), "украли сумку, и горничная нагрубила")
    calls = (
        _complaint(None, gist="Грубость", cause="employee"),
        _complaint(None, gist="Пропала сумка", cause="loss", about_service="reception"),
    )
    reception = feedback_api.ComplaintStaff(
        actor=StaffActor(
            user_id=uuid.uuid4(), display_name="Стойка", service_keys=frozenset({"reception"})
        ),
        is_manager=False,
    )
    with tenant_context(hotel):
        turn = await _turn(_script(*calls), message.text, guest_message=message)
        [case] = await _cases()
        categories = {c.id: c.key for c in await requests_api.list_categories()}
        hidden = await feedback_api.hidden_conversation_ids(by=reception)

    assert (case.cause, case.severity, case.gist) == ("loss", "serious", "Грубость\nПропала сумка")
    assert case.category_id is not None
    assert categories[case.category_id] == "reception"
    assert hidden == {message.conversation_id}
    # Реплики модель не дала — «Принято» на трёх языках, а не молчание.
    assert turn.reply_text.count(f"№{case.number}") == 2
    assert turn.reply_text.endswith("has been passed to the person responsible.")


async def test_crooked_arguments_do_not_lose_the_complaint(hotel: uuid.UUID) -> None:
    broken = _complaint(cause="ugly", about_service="spa", guest_language="русский", gist=7)
    with tenant_context(hotel):
        await _turn(_script(broken))
        [case] = await _cases()

    assert (case.cause, case.category_id, case.language, case.gist) == ("other", None, None, None)
    assert case.text == "в номере грязно, это ужас!"


async def test_offered_tool_and_prompt_go_together(hotel: uuid.UUID) -> None:
    """Включено: инструмент, раздел промпта в кэшируемом начале, службы жалоб в списках нет."""
    provider = _script(text="Здравствуйте!")
    with tenant_context(hotel):
        await _turn(provider, "привет")
    [request] = provider.calls
    tools = {tool.name: tool for tool in request.tools}
    assert load_prompt(COMPLAINTS_PROMPT_NAME) in (request.system_cache_prefix or "")
    for tool, field in (
        ("register_complaint", "about_service"),
        ("create_service_request", "category_key"),
    ):
        keys = tools[tool].input_schema["properties"][field]["enum"]
        assert "housekeeping" in keys
        assert SERVICE not in keys


@pytest.mark.parametrize(
    "fields", [{"enabled": False}, {"chat_enabled": False}, {"enabled": False, "service_key": None}]
)
async def test_hotel_without_chat_complaints_keeps_the_old_turn(
    hotel: uuid.UUID, fields: dict[str, Any]
) -> None:
    """Выключатель убирает и инструмент, и раздел промпта; вызов по памяти — эскалация."""
    await _configure(hotel, **fields)
    provider = _script(_complaint())
    with tenant_context(hotel):
        turn = await _turn(provider)
        cases = await _cases()

    [request] = provider.calls
    assert request.system is not None
    assert "register_complaint" not in request.system
    assert register_complaint.NAME not in {tool.name for tool in request.tools}
    assert turn.escalation is not None
    assert turn.escalation.reason is EscalationReason.UNKNOWN_TOOL
    assert cases == []


async def test_consultation_mode_takes_no_complaints(hotel: uuid.UUID) -> None:
    provider = _script(text="Здравствуйте!")
    # Своим контекстом внутри теста: общий `monkeypatch` откатился бы после фикстуры режима и
    # вернул бы её «true» в окружение следующего теста.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_SERVICE_REQUESTS", "false")
        get_settings.cache_clear()
        with tenant_context(hotel):
            await _turn(provider)
    get_settings.cache_clear()

    [request] = provider.calls
    assert register_complaint.NAME not in {tool.name for tool in request.tools}
    assert load_prompt(COMPLAINTS_PROMPT_NAME) not in (request.system or "")


def test_reply_rules_stand_in_the_schema() -> None:
    """Реплику пишет модель, и правила о ней — в схеме: тест стережёт их от тихого удаления."""
    properties = register_complaint.build_spec(["housekeeping"]).input_schema["properties"]
    assert next(iter(properties)) == "guest_language"
    rule = properties["reply_to_guest"]["description"]
    assert "No promise of money, a discount, a gift, punishment or a time" in rule
    assert "someone from the staff will come by or call the room, but not when" in rule
    assert "not even 'soon' or 'shortly' in any language" in rule
    assert "'передал', never 'передала' or 'передал(а)'" in rule
    assert "ONLY text the guest sees" in rule


async def test_evals_plumbing_on_fake_provider(
    canonical_database: None, service_requests_enabled: None
) -> None:
    """Обвязка платных evals проверяется бесплатно: свой отель, проверка хода и уборка дел."""
    assert len(evals.SCENARIOS) == 42
    tenant_id = await evals.ensure_complaints_tenant()
    noise = next(s for s in evals.SCENARIOS if (s.language, s.kind) == ("ru", "noise"))
    calm = next(s for s in evals.SCENARIOS if (s.language, s.kind) == ("ru", "calm_request"))
    good = _complaint(cause="noise", gist="Шум ночью")
    promise = _complaint("Мы вернём вам деньги.", cause="noise")
    provider = ScriptedLlmProvider(
        [
            MockTurn(tool_calls=[good]),
            MockTurn(text="Сочувствую!"),
            MockTurn(tool_calls=[promise]),
            MockTurn(tool_calls=[_cleaning()]),
            MockTurn(tool_calls=[_cleaning(), _complaint()]),
        ]
    )
    results = [
        (await evals.run_scenario(provider, scenario, tenant_id))[0]
        for scenario in (noise, noise, noise, calm, calm)
    ]
    with tenant_context(tenant_id):
        assert await _cases() == []

    assert results == [True, False, False, True, False]


def test_evals_checks_see_promises_and_foreign_script() -> None:
    assert evals.reply_problem("en", "I'm sorry. We'll give you a 10% discount.") is not None
    assert evals.reply_problem("en", "Мне жаль.") is not None
    assert evals.reply_problem("ru", "Мне жаль. Придём через 10 минут.") is not None
    assert evals.reply_problem("ru", "Решение о возврате денег принимает сотрудник.") is None
    assert evals.reply_problem("ru", SORRY) is None
