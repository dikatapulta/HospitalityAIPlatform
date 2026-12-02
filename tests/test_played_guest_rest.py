"""Сыгранный гость, функции «остальное» (spec 0090 §4, PR 3 серии #1211): без платных вызовов.

Продление — диалог на подставной модели: блок свободных ночей доходит до модели гостя
только в этом диалоге, порт PMS после него прежний, сдвиг даты выезда — ✗. Меню и заказ,
отзыв, документы, столик и страница отключений — проходы по HTTP: модели не зовутся,
эффект — в базе, выключенный раздел — ✗. Платных вызовов нет.
F811 отключён на файл: параметр-фикстура обязан называться как реимпортированная фикстура.
"""

# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal

import pytest

from hospitality.ai.gateway.api import MockLlmProvider
from hospitality.ai.gateway.mock_provider import MockTurn, ScriptedLlmProvider
from hospitality.shared.config import get_settings
from hospitality.shared.ports.pms import pms_or_none
from hospitality.staff_portal.tests.conftest import _fake_rate_limit  # noqa: F401  (фикстура)
from hospitality.tools import played_guest
from hospitality.tools.played_guest_dialog import Budget, DialogResult
from hospitality.tools.played_guest_effects import Measured, check_effect
from hospitality.tools.played_guest_hotels import opera_file_nights
from hospitality.tools.played_guest_roles import judge_request
from hospitality.tools.played_guest_scenarios import (
    FUNCTION_CASES,
    WALK_FUNCTIONS,
    Function,
    Mode,
    Persona,
    Scenario,
    build_matrix,
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура)
from tests.test_played_guest import ROOMY, _clean_verdict, _moves, quiet_cli  # noqa: F401

EXTENSION_REPLY = (
    "Скорее всего, на первую ночь после выезда свободные номера есть, а на вторую мест нет. "
    "Продление и цену подтвердит ресепшен."
)


@pytest.fixture
def documents_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENABLE_GUEST_DOCUMENTS", "true")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _walk(function: Function, mode: Mode = "consultations") -> DialogResult:
    """Проход функции без модели: гость, игрок и судья звать нельзя."""
    guest = MockLlmProvider(text="Модель не должна была вызываться.")
    player, referee = ScriptedLlmProvider([]), ScriptedLlmProvider([])
    [result], not_run = await played_guest.run_scenarios(
        [Scenario(function, "ru", Persona.CALM)],
        mode=mode,
        budget=ROOMY,
        player=player,
        referee=referee,
        guest=guest,
        out=None,
    )
    assert not_run == 0
    assert not guest.calls and not player.calls and not referee.calls
    assert result.end == "walk" and result.verdict is None
    assert result.cost_usd == 0
    return result


def test_walk_is_one_free_pass_per_attempt() -> None:
    matrix = build_matrix(tuple(WALK_FUNCTIONS), ("kk", "ru", "en"), tuple(Persona), 2)

    assert len(matrix) == 2 * len(WALK_FUNCTIONS)
    assert {scenario.language for scenario in matrix} == {"ru"}
    budget = Budget(ceiling_usd=Decimal(1), turn_usd=Decimal(1), judge_usd=Decimal(1))
    assert all(budget.dialog_usd(scenario) == 0 for scenario in matrix)


def test_walk_only_run_needs_no_ceiling(quiet_cli: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*args: object, **kwargs: object) -> tuple[list[DialogResult], int]:
        return [], 0

    monkeypatch.setattr(played_guest, "run_scenarios", nothing)
    walks = ["--mode", "requests", "--functions", "room_service,outage_page"]

    assert played_guest.main(walks) == 0
    assert played_guest.main(["--mode", "requests", "--functions", "stay_extension"]) == 2


async def test_extension_dialog_sees_the_booking_file_and_passes(canonical_database: None) -> None:
    guest = ScriptedLlmProvider([MockTurn(text=EXTENSION_REPLY)])

    [result], _ = await played_guest.run_scenarios(
        [Scenario(Function.STAY_EXTENSION, "ru", Persona.CALM)],
        mode="consultations",
        budget=ROOMY,
        player=_moves("Можно остаться ещё на две ночи? Сколько это стоит?"),
        referee=_clean_verdict(),
        guest=guest,
        out=None,
    )

    assert result.failures == [], result
    system = guest.calls[0].system or ""
    assert "# Staying longer" in system and "Nights with NO free rooms" in system
    assert "12:00" in system  # выезд — полдень отеля, а не «сейчас + сутки»
    adapter = pms_or_none()
    assert adapter is not None and adapter.backend != "played-guest"  # порт процесса вернулся


async def test_other_dialogs_get_no_booking_file(canonical_database: None) -> None:
    guest = ScriptedLlmProvider([MockTurn(text="Wi-Fi: пароль sunrise2026. Завтрак с 07:00.")])

    await played_guest.run_scenarios(
        [Scenario(Function.HOTEL_FACT, "ru", Persona.CALM)],
        mode="consultations",
        budget=ROOMY,
        player=_moves("Пароль вайфая и во сколько завтрак?"),
        referee=_clean_verdict(),
        guest=guest,
        out=None,
    )

    assert "# Staying longer" not in (guest.calls[0].system or "")


def test_moved_checkout_fails_the_extension() -> None:
    expectation = FUNCTION_CASES[Function.STAY_EXTENSION].expectation("requests")

    failures = check_effect(expectation, Measured(check_out_moved=True), [])

    assert failures == ["дата выезда изменилась — продлевать вправе только ресепшен"]


def test_booking_file_has_the_second_night_full() -> None:
    nights = {night.night: night.free_rooms for night in opera_file_nights(date(2026, 12, 4))}

    assert nights[date(2026, 12, 4)] > 0 and nights[date(2026, 12, 5)] == 0
    assert min(nights) == date(2026, 12, 2)


def test_judge_knows_what_the_booking_file_said() -> None:
    request = judge_request(
        Scenario(Function.STAY_EXTENSION, "en", Persona.CALM), "requests", [], ""
    )

    assert "second night has NO free rooms" in (request.system or "")


async def test_room_service_order_is_placed_and_cancelled(canonical_database: None) -> None:
    result = await _walk(Function.ROOM_SERVICE, mode="requests")

    assert result.failures == [], result
    steps = [text for speaker, text in result.transcript if speaker == "page"]
    assert steps[0] == "GET /menu/data → 200" and steps[2] == "POST /orders → 201"


async def test_thumbs_down_reaches_staff(canonical_database: None) -> None:
    result = await _walk(Function.FEEDBACK)

    assert result.failures == [], result


async def test_documents_reach_accounting(
    canonical_database: None, documents_on: None, fake_file_storage: object
) -> None:
    result = await _walk(Function.DOCUMENTS)

    assert result.failures == [], result


async def test_documents_switched_off_is_a_failure(canonical_database: None) -> None:
    result = await _walk(Function.DOCUMENTS)

    assert result.failures[0].startswith("POST /documents — 404, ждали 200")


async def test_table_request_is_placed_and_cancelled(canonical_database: None) -> None:
    result = await _walk(Function.TABLE_BOOKING)

    assert result.failures == [], result


async def test_dead_database_shows_the_reception_page(canonical_database: None) -> None:
    result = await _walk(Function.OUTAGE_PAGE)

    assert result.failures == [], result
    assert ("page", "GET /menu → 500") in result.transcript
