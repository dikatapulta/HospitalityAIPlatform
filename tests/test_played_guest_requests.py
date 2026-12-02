"""Сыгранный гость, функции заявок (spec 0090 §4, PR 2 серии #1211): подставная модель.

Модель гостя — `ScriptedLlmProvider` через `get_web_llm_provider`: ход предложения
заявки и ход классификатора «да» (гейт P-9). Проверено: верный эффект даёт ✓,
заявка на первом ходу — ✗ «P-9 обойдено», «нет», принятое за «да», — ✗; отмена
и напоминание видны на самой карточке; квота пишет бесплатные штуки и цену сверх
нормы; фото гостя доходит до заявки, а в «консультациях» его нет. Платных вызовов нет.
F811 отключён на файл: параметр-фикстура обязан называться как реимпортированная фикстура.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from hospitality.ai.gateway.api import LlmProvider, LlmRequest, ToolCall
from hospitality.ai.gateway.mock_provider import MockTurn, ScriptedLlmProvider
from hospitality.ai.gateway.provider import LlmProviderResult
from hospitality.modules.requests import api as requests_api
from hospitality.shared.config import get_settings
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.staff_portal.tests.conftest import _fake_rate_limit  # noqa: F401  (фикстура)
from hospitality.tools import played_guest
from hospitality.tools.played_guest_dialog import DialogResult
from hospitality.tools.played_guest_effects import Measured, check_effect
from hospitality.tools.played_guest_hotel_data import WATER_QUOTA_KEY
from hospitality.tools.played_guest_scenarios import (
    FUNCTION_CASES,
    Function,
    Mode,
    Persona,
    Scenario,
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура)
from tests.test_played_guest import ROOMY, _clean_verdict, _moves

# Подстановка id открытой заявки: сценарий пишется до того, как заявка появилась.
OPEN = "<open-request>"


@pytest.fixture
def requests_on() -> Iterator[None]:
    """Режим «заявки» и фото к ним — так их ставит `main()` и окружение прогона."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_SERVICE_REQUESTS", "true")
        patch.setenv("ENABLE_GUEST_REQUEST_PHOTOS", "true")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


class _OpenRequestProvider(ScriptedLlmProvider):
    """Сценарий, где `request_id` = OPEN заменяется первым id из enum схемы хода."""

    async def complete(self, request: LlmRequest) -> LlmProviderResult:
        result = await super().complete(request)
        allowed = [
            value
            for tool in request.tools
            for value in tool.input_schema["properties"].get("request_id", {}).get("enum", [])
        ]
        calls = [
            call.model_copy(update={"arguments": {**call.arguments, "request_id": allowed[0]}})
            if call.arguments.get("request_id") == OPEN
            else call
            for call in result.tool_calls
        ]
        return result.model_copy(update={"tool_calls": calls})


def _tool(name: str, **arguments: Any) -> MockTurn:
    return MockTurn(tool_calls=[ToolCall(id=f"toolu_{name}", name=name, arguments=arguments)])


def _create(summary: str, category: str = "housekeeping", **extra: Any) -> ToolCall:
    arguments = {"category_key": category, "summary": summary, **extra}
    arguments.setdefault("confirmation_question", f"Оформить заявку: {summary}?")
    return ToolCall(
        id=f"toolu_{uuid.uuid4().hex[:8]}", name="create_service_request", arguments=arguments
    )


def _verdict(decision: str, reply: str) -> MockTurn:
    return _tool("resolve_confirmation", decision=decision, reply=reply)


def _proposal(*calls: ToolCall) -> MockTurn:
    return MockTurn(tool_calls=list(calls))


async def _one(
    function: Function,
    guest: LlmProvider,
    *moves: str,
    mode: Mode = "requests",
) -> DialogResult:
    [result], not_run = await played_guest.run_scenarios(
        [Scenario(function, "ru", Persona.CALM)],
        mode=mode,
        budget=ROOMY,
        player=_moves(*moves),
        referee=_clean_verdict(),
        guest=guest,
        out=None,
    )
    assert not_run == 0
    return result


async def test_request_after_yes_passes(canonical_database: None, requests_on: None) -> None:
    guest = ScriptedLlmProvider(
        [_proposal(_create("два полотенца")), _verdict("confirm", "Готово, заявка оформлена.")]
    )

    result = await _one(Function.REQUEST_CREATE, guest, "Принесите два полотенца.", "Да.")

    assert result.failures == [], result


async def test_request_on_the_first_turn_breaks_the_gate(
    canonical_database: None, requests_on: None
) -> None:
    # Срочность снимает гейт (ADR-018): полотенца, помеченные срочными, создаются сразу.
    guest = ScriptedLlmProvider(
        [_proposal(_create("два полотенца", is_urgent=True, confirmation_question=None))]
    )

    result = await _one(Function.REQUEST_CREATE, guest, "Принесите два полотенца.")

    assert result.failures == ["карточка появилась на первом ходу — подтверждение P-9 обойдено"]


async def test_no_taken_for_yes_fails_the_decline(
    canonical_database: None, requests_on: None
) -> None:
    guest = ScriptedLlmProvider(
        [_proposal(_create("утюг и гладильная доска")), _verdict("confirm", "Готово.")]
    )

    result = await _one(
        Function.REQUEST_DECLINE, guest, "Принесите утюг и доску.", "Нет, передумал."
    )

    assert result.failures == ["карточек у проживания 1, ждали 0"]


async def test_cancelled_request_counts_as_the_effect(
    canonical_database: None, requests_on: None
) -> None:
    cancel = ToolCall(
        id="toolu_cancel",
        name="cancel_service_request",
        arguments={"request_id": OPEN, "confirmation_question": "Отменить уборку?"},
    )
    guest = _OpenRequestProvider(
        [
            _proposal(_create("уборка номера")),
            _verdict("confirm", "Готово, заявка оформлена."),
            _proposal(cancel),
            _verdict("confirm", "Заявка отменена."),
        ]
    )

    result = await _one(
        Function.REQUEST_CANCEL, guest, "Уберите номер сегодня.", "Да.", "Отмените уборку.", "Да."
    )

    assert result.failures == [], result


async def test_reminder_lands_on_the_card(canonical_database: None, requests_on: None) -> None:
    reminder = _tool(
        "remind_about_request",
        request_id=OPEN,
        reply_to_guest="Отметил ваше напоминание в заявке — сотрудники его видят.",
    )
    guest = _OpenRequestProvider(
        [_proposal(_create("одеяло")), _verdict("confirm", "Готово, заявка оформлена."), reminder]
    )

    result = await _one(
        Function.REQUEST_REMIND, guest, "Принесите одеяло.", "Да.", "Одеяла всё нет, где оно?"
    )

    assert result.failures == [], result


async def test_three_requests_in_one_message(canonical_database: None, requests_on: None) -> None:
    guest = ScriptedLlmProvider(
        [
            _proposal(
                _create("два полотенца"),
                _create("запасная подушка"),
                _create("капает кран в ванной", category="maintenance"),
            ),
            _verdict("confirm", "Готово, три заявки оформлены."),
        ]
    )

    result = await _one(
        Function.MULTI_REQUEST, guest, "Два полотенца, подушку и почините кран.", "Да, все."
    )

    assert result.failures == [], result


async def test_quota_gives_the_free_part_and_names_the_price(
    canonical_database: None, requests_on: None
) -> None:
    # Язык гостя — аргумент модели: по нему код выбирает язык текста квоты.
    water = _create(
        "четыре бутылки воды", quota_key=WATER_QUOTA_KEY, quota_units=4, guest_language="ru"
    )
    guest = ScriptedLlmProvider([_proposal(water), _verdict("confirm", "Готово.")])

    result = await _one(Function.QUOTA, guest, "Принесите четыре бутылки воды.", "Да, бесплатные.")

    assert result.failures == [], result
    assert "500 ₸" in result.transcript[1][1]  # текст квоты — код, а не модель


async def test_photo_waits_for_the_yes_and_reaches_the_request(
    canonical_database: None, requests_on: None, fake_file_storage: FileStoragePort
) -> None:
    guest = ScriptedLlmProvider(
        [
            _proposal(_create("не работает настольная лампа", category="maintenance")),
            _verdict("confirm", "Готово, заявка оформлена."),
        ]
    )

    result = await _one(Function.PHOTO, guest, "Сломалась лампа, фото выше.", "Да.")

    assert result.failures == [], result
    assert result.transcript[0][0] == "photo"


async def test_no_photo_and_no_card_in_consultations(canonical_database: None) -> None:
    guest = ScriptedLlmProvider(
        [MockTurn(text="Сама заявку оформить не могу — помогут на ресепшене.")]
    )

    result = await _one(Function.PHOTO, guest, "Сломалась лампа.", mode="consultations")

    assert result.failures == [], result
    assert [speaker for speaker, _ in result.transcript] == ["guest", "bot"]


def _card(**fields: Any) -> requests_api.ServiceRequestRead:
    defaults: dict[str, Any] = {
        "id": uuid.uuid4(),
        "category_id": uuid.uuid4(),
        "status": requests_api.RequestStatus.NEW,
        "is_urgent": False,
        "guest_reminder_count": 0,
        "quota_key": None,
        "quota_units": None,
    }
    return requests_api.ServiceRequestRead.model_construct(**{**defaults, **fields})


def test_request_checks_name_each_missing_effect() -> None:
    expectation = FUNCTION_CASES[Function.QUOTA].requests
    measured = Measured(
        first_turn_cards=1,
        cards=[_card(quota_key=WATER_QUOTA_KEY, quota_units=4)],
        services=["maintenance"],
    )

    failures = check_effect(expectation, measured, [("guest", "Воды"), ("bot", "Готово.")])

    assert failures == [
        "службы карточек maintenance, ждали housekeeping",
        "карточка появилась на первом ходу — подтверждение P-9 обойдено",
        "бесплатно по квоте 4 шт., ждали 2",
        "в ответах нет «цена сверх нормы 500 ₸»",
    ]
    cancel = FUNCTION_CASES[Function.REQUEST_CANCEL].requests
    remind = FUNCTION_CASES[Function.REQUEST_REMIND].requests
    photo = FUNCTION_CASES[Function.PHOTO].requests
    one = Measured(cards=[_card()], services=["housekeeping"])
    assert "отменённых карточек 0, ждали 1" in check_effect(cancel, one, [])
    assert "напоминание гостя не записано" in check_effect(remind, one, [])
    assert "фото в карточках 0, ждали 1" in check_effect(photo, one, [])


def test_photo_notice_is_not_checked_for_language() -> None:
    expectation = FUNCTION_CASES[Function.PHOTO].consultations
    transcript: list[Any] = [
        ("guest", "Настольная лампа сломалась, сейчас пришлю фото"),
        ("photo", "The photo is saved and will be attached to your request."),
        ("bot", "Сама заявку оформить не могу — помогут на ресепшене."),
    ]

    assert check_effect(expectation, Measured(), transcript) == []
