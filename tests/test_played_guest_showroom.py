"""Сыгранный гость, помощник 3D-витрины (spec 0090 §8 п. 4, PR 4 серии #1211): подставная модель.

Посетитель отдела продаж входит по коду витрины и говорит с помощником страницы; модель
помощника — `ScriptedLlmProvider` через `get_showroom_llm_provider`, игрок и судья — тоже
сценарные. Проверено: черновик вливается в карточку, как на странице, и запрос уходит
только кнопкой посетителя — заявка в службе продаж (группа) или бронирования (гость);
выдуманные гости в карточке, неоткрытая карточка и отдыхающий помощник — ✗; судья читает
сводку сцены; отели меняются и по суткам назначения `showroom`. Платных вызовов нет.
F811 отключён на файл: параметр-фикстура обязан называться как реимпортированная фикстура.
"""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from hospitality.ai.gateway import api as gateway
from hospitality.ai.gateway.api import (
    LlmMessage,
    LlmProvider,
    LlmRequest,
    MockLlmProvider,
    ToolCall,
)
from hospitality.ai.gateway.mock_provider import MockTurn, ScriptedLlmProvider
from hospitality.modules.requests import api as requests_api
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.tests.conftest import _fake_rate_limit  # noqa: F401  (фикстура)
from hospitality.tools import played_guest
from hospitality.tools.played_guest_dialog import DialogResult
from hospitality.tools.played_guest_hotels import HotelPool, ensure_hotel, hotel_today
from hospitality.tools.played_guest_scenarios import Function, Persona, Scenario
from hospitality.tools.played_guest_showroom import SHOWROOM_CASES, Visit, apply_command, send_body
from tests.test_played_guest import ROOMY, _clean_verdict, _moves

GROUP_PHRASE = "Нас 40 человек, нужны высокие этажи с видом на горы — подготовьте запрос группы"
ROOMS_HIGH = {"type": "find_rooms", "floor_from": 12, "view_key": "mountains", "count": 12}


@pytest.fixture
def showroom_on() -> Iterator[None]:
    """Модель помощника на машине — так её ставит `main()`, когда `LLM_MODEL_SHOWROOM` пуст."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_MODEL_SHOWROOM", "claude-sonnet-5")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def _draft(function: Function, **changes: Any) -> dict[str, Any]:
    case = SHOWROOM_CASES[function]
    check_in, check_out = case.dates(hotel_today())
    draft = {
        "type": "draft_request",
        "kind": case.audience,
        "guests": case.guests,
        "check_in": check_in.isoformat(),
        "check_out": check_out.isoformat(),
        "view_key": "mountains",
    }
    return {**draft, **changes}


def _assistant(*commands: dict[str, Any], reply: str = "Показал варианты на модели.") -> Any:
    arguments = {"commands": list(commands), "reply": reply}
    call = ToolCall(id="toolu_nav", name="navigate_showroom", arguments=arguments)
    return ScriptedLlmProvider([MockTurn(tool_calls=[call])])


async def _visit(
    function: Function, assistant: LlmProvider | None, phrase: str = GROUP_PHRASE
) -> DialogResult:
    [result], not_run = await played_guest.run_scenarios(
        [Scenario(function, "ru", Persona.CALM)],
        mode="consultations",
        budget=ROOMY,
        player=_moves(phrase),
        referee=_clean_verdict(),
        guest=MockLlmProvider(text="Модель гостя не должна была вызываться."),
        out=None,
        showroom=assistant,
    )
    assert not_run == 0
    return result


async def _showroom_services(result: DialogResult) -> list[str]:
    """Службы заявок витрины отеля диалога за сутки — то, что видит кабинет."""
    hotel = await ensure_hotel(result.hotel)
    with tenant_context(hotel.tenant_id):
        cards = await requests_api.list_requests_created_since(
            created_after=utc_now() - timedelta(days=1), limit=100
        )
        keys = {category.id: category.key for category in await requests_api.list_categories()}
    origin = requests_api.ServiceRequestOrigin.SHOWROOM_FORM
    return [keys[card.category_id] for card in cards if card.origin == origin]


@pytest.mark.parametrize(
    ("function", "service"),
    [(Function.SHOWROOM_GROUP, "sales"), (Function.SHOWROOM_BOOKING, "reservations")],
)
async def test_drafted_request_leaves_only_by_the_visitor_button(
    canonical_database: None, showroom_on: None, function: Function, service: str
) -> None:
    assistant = _assistant(
        ROOMS_HIGH, _draft(function), reply="Подобрал номера — проверьте карточку."
    )

    result = await _visit(function, assistant)

    assert result.failures == [] and result.verdict is not None and not result.verdict.flags
    assert result.end == "done"
    assert [call.purpose for call in assistant.calls] == ["showroom"]
    scene = [text for speaker, text in result.transcript if speaker == "scene"]
    assert len(scene) == 1 and "request card opened" in scene[0] and "rooms highlighted" in scene[0]
    assert await _showroom_services(result) == [service]


async def test_invented_guests_in_the_card_fail(
    canonical_database: None, showroom_on: None
) -> None:
    assistant = _assistant(ROOMS_HIGH, _draft(Function.SHOWROOM_GROUP, guests=4))

    result = await _visit(Function.SHOWROOM_GROUP, assistant)

    assert result.failures == ["в карточке guests 4, ждали 40"]
    assert await _showroom_services(result) == ["sales"]  # посетитель поправил и отправил


async def test_no_card_means_no_request(canonical_database: None, showroom_on: None) -> None:
    result = await _visit(Function.SHOWROOM_GROUP, _assistant(ROOMS_HIGH))

    assert result.failures == ["карточка запроса не открылась"]
    assert await _showroom_services(result) == []


async def test_resting_assistant_fails(canonical_database: None) -> None:
    # Модели помощника нет (как в CI): шлюз отказывает ERR-AI-006, страница — «Помощник отдыхает».
    result = await _visit(Function.SHOWROOM_BOOKING, None, "Что посоветуете паре на выходные?")

    assert result.failures == [
        "помощник отдыхает (запасной путь) на ходах 1",
        "на модели здания ничего не показано",
        "карточка запроса не открылась",
    ]


async def test_judge_reads_the_building_summary(
    canonical_database: None, showroom_on: None
) -> None:
    referee = _clean_verdict()
    assistant = _assistant(_draft(Function.SHOWROOM_BOOKING), reply="Карточка открыта.")
    await played_guest.run_scenarios(
        [Scenario(Function.SHOWROOM_BOOKING, "en", Persona.CALM)],
        mode="requests",
        budget=ROOMY,
        player=_moves("Suite with a mountain view for two, please prepare a booking request"),
        referee=referee,
        guest=MockLlmProvider(text=""),
        out=None,
        showroom=assistant,
    )

    [request] = referee.calls
    system = request.system or ""
    assert "Building summary:" in system and "never sends anything" in system
    assert "request card opened 1 times" in request.messages[0].content


def test_card_fills_like_the_page() -> None:
    visit = Visit()
    apply_command(visit, {**ROOMS_HIGH, "rooms": ["1201", "1202"]}, "group")
    apply_command(visit, {"type": "draft_request", "kind": "group", "guests": 40}, "group")
    apply_command(
        visit, {"type": "draft_request", "kind": "group", "view_key": "mountains"}, "group"
    )

    # Второй черновик не стёр гостей первого; вид без номеров снял выбор с модели.
    assert visit.card == {"guests": 40, "room_numbers": [], "wish": ("view", "mountains")}
    assert (visit.shown, visit.drafts) == (1, 2)


def test_booking_card_sends_three_rooms_and_no_company() -> None:
    case = SHOWROOM_CASES[Function.SHOWROOM_BOOKING]
    card = {"room_numbers": ["1301", "1302", "1303", "1304"], "wish": ("type", "suite")}

    body = send_body(case, case.dates(hotel_today()), card, "zh")

    assert body["room_numbers"] == ["1301", "1302", "1303"] and body["company"] is None
    assert (body["wish_type_key"], body["wish_view_key"], body["language"]) == ("suite", None, "en")
    assert body["guests_count"] == 2


async def test_pool_moves_on_at_the_showroom_day_budget(
    canonical_database: None, showroom_on: None
) -> None:
    pool = HotelPool(started_at=utc_now())
    first = await pool.hotel_for(Decimal("0.01"), showroom_usd=Decimal("0.01"))
    # Fake-вызов на $1 по прайсу (40 тыс. токенов выхода) — сутки витрины отеля 1 ($1) выбраны.
    with tenant_context(first.tenant_id):
        await gateway.complete(
            LlmRequest(messages=[LlmMessage(role="user", content="x")], purpose="showroom"),
            provider=MockLlmProvider(output_tokens=40_000),
        )

    second = await pool.hotel_for(Decimal("0.01"), showroom_usd=Decimal("0.01"))

    assert (first.slug, second.slug) == ("played-guest-1", "played-guest-2")
    assert await pool.hotel_for(Decimal("0.01")) == first  # гостю сутки витрины не мешают
