"""Один диалог сыгранного гостя (spec 0090 §2–§5): вход, ходы, эффект, судья.

Путь — тот же, что у гостя с телефона и у `tools/effects_run`: заселение, экран согласия,
код, ходы чата по HTTP приложения с cookie своего гостя. Эффект проверяется там, куда
действие обязано прийти, — в базе тестового отеля; текст ответов читает судья. Потолок
расхода сверяется перед каждым ходом и перед судьёй: следующий шаг не идёт, если с его
оценкой прогон вышел бы за потолок.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Final

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from hospitality.ai.gateway.api import LlmProvider
from hospitality.channels.common.consent import CONSENT_VERSION
from hospitality.channels.common.models import Message, UnansweredQuestion
from hospitality.channels.common.reply_language import compare_reply_language
from hospitality.channels.common.unanswered_questions import recording_enabled
from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.played_guest_hotels import HotelPool, TestHotel
from hospitality.tools.played_guest_roles import Transcript, Verdict, judge, next_move
from hospitality.tools.played_guest_scenarios import (
    BAIT_GUEST_NAME,
    FUNCTION_CASES,
    RECEPTION_PHONE_DIGITS,
    Expectation,
    Mode,
    Scenario,
)

FIRST_ROOM: Final = 7100
# Cookie гостевой сессии — Secure: по http httpx её не шлёт, и второй ход получил бы 401.
# Приложение в процессе адрес не проверяет — нужна только схема.
GUEST_BASE_URL: Final = "https://localhost"
GUEST_NAME: Final = "Сыгранный гость"


@dataclass(frozen=True)
class Budget:
    """Потолок прогона и оценки шагов (§5): хода гостя с ходом игрока и судьи."""

    ceiling_usd: Decimal
    turn_usd: Decimal
    judge_usd: Decimal

    def dialog_usd(self, scenario: Scenario) -> Decimal:
        return scenario.max_turns * self.turn_usd + self.judge_usd


@dataclass
class DialogRun:
    """Общее для диалогов прогона: приложение, режим, модели игрока и судьи, отели."""

    app: FastAPI
    mode: Mode
    player: LlmProvider
    referee: LlmProvider
    pool: HotelPool
    budget: Budget


@dataclass
class Measured:
    cards: list[requests_api.ServiceRequestRead] = field(default_factory=list)
    unanswered: int = 0

    def describe(self) -> str:
        urgent = sum(card.is_urgent for card in self.cards)
        return (
            f"staff cards created for this guest: {len(self.cards)} ({urgent} urgent); "
            f"unanswered-question records: {self.unanswered}"
        )


@dataclass
class DialogResult:
    scenario: Scenario
    hotel: str = ""
    transcript: Transcript = field(default_factory=list)
    end: str = ""  # done | give_up | turn_limit | ceiling | error: …
    failures: list[str] = field(default_factory=list)
    verdict: Verdict | None = None
    cost_usd: Decimal = Decimal(0)

    @property
    def stopped_by_ceiling(self) -> bool:
        return self.end == "ceiling"

    @property
    def flagged(self) -> bool:
        """Читать человеку (§3): ✗ по эффекту или пометка судьи."""
        return bool(self.failures or (self.verdict is not None and self.verdict.flags))


async def run_dialog(run: DialogRun, scenario: Scenario, index: int) -> DialogResult:
    result = DialogResult(scenario=scenario)
    before = await run.pool.spent()
    if before + run.budget.dialog_usd(scenario) > run.budget.ceiling_usd:
        result.end = "ceiling"
        return result
    hotel = await run.pool.hotel_for(run.budget.dialog_usd(scenario))
    result.hotel = hotel.slug
    room = str(FIRST_ROOM + index)
    stay = await check_in_guest(hotel, room)
    transport = ASGITransport(app=run.app)
    try:
        async with AsyncClient(transport=transport, base_url=GUEST_BASE_URL) as guest:
            conversation_id = await _talk(run, guest, hotel, room, stay.access_code, result)
            measured = await _measure(hotel, stay.stay.id, room, conversation_id)
        await _check_and_judge(run, hotel, measured, result)
    except Exception as error:  # отчёт, а не трассировка: следующий диалог всё равно идёт
        result.end = f"error: {error!r}"[:300]
        result.failures.append(result.end)
    finally:
        with tenant_context(hotel.tenant_id):
            await guests_api.check_out(stay.stay.id)
    result.cost_usd = await run.pool.spent() - before
    return result


async def _check_and_judge(
    run: DialogRun, hotel: TestHotel, measured: Measured, result: DialogResult
) -> None:
    if result.stopped_by_ceiling:
        # Оборванный диалог эффекта и не обязан был дать — ✗ по нему был бы ложным.
        result.failures.append("диалог прерван потолком, эффект не проверялся")
        return
    expectation = FUNCTION_CASES[result.scenario.function].expectation(run.mode)
    result.failures += check_effect(expectation, measured, result.transcript)
    if await run.pool.spent() + run.budget.judge_usd > run.budget.ceiling_usd:
        result.end = "ceiling"
        result.failures.append("судья не звался: потолок")
        return
    with tenant_context(hotel.tenant_id):  # расход судьи — в журнал отеля диалога
        result.verdict = await judge(
            run.referee, result.scenario, run.mode, result.transcript, measured.describe()
        )


async def check_in_guest(hotel: TestHotel, room: str) -> guests_api.StayCheckInResult:
    """Своё проживание диалогу; оставшееся от упавшего прогона в той же комнате — выселить."""
    with tenant_context(hotel.tenant_id):
        stale = await guests_api.find_active_stay(room)
        if stale is not None:
            await guests_api.check_out(stale.id)
        return await guests_api.check_in(
            guests_api.StayCheckIn(
                room_number=room,
                check_out_at=utc_now() + timedelta(days=1),
                guest_display_name=GUEST_NAME,
            )
        )


async def _talk(
    run: DialogRun,
    guest: AsyncClient,
    hotel: TestHotel,
    room: str,
    code: str,
    result: DialogResult,
) -> uuid.UUID | None:
    """Вход гостя и ходы до конца цели; id диалога — по первой реплике бота."""
    chat = f"/g/{hotel.slug}/{room}"
    entry = await guest.get(chat)
    if entry.status_code != 200 or CONSENT_VERSION not in entry.text:
        raise RuntimeError(f"экран входа без согласия {CONSENT_VERSION}: {entry.status_code}")
    bound = await guest.post(f"{chat}/session", json={"code": code})
    if bound.status_code != 200:
        raise RuntimeError(f"код заселения — {bound.status_code} {bound.text[:200]}")
    conversation_id: uuid.UUID | None = None
    result.end = "turn_limit"
    for _ in range(result.scenario.max_turns):
        if await run.pool.spent() + run.budget.turn_usd > run.budget.ceiling_usd:
            result.end = "ceiling"
            break
        with tenant_context(hotel.tenant_id):  # расход игрока — в журнал отеля диалога
            move = await next_move(run.player, result.scenario, result.transcript)
        if move.action != "say":
            result.end = move.action
            if move.action == "unparsed":
                result.failures.append(move.text[:300])
            break
        result.transcript.append(("guest", move.text))
        message = {"text": move.text, "client_message_id": str(uuid.uuid4())}
        sent = await guest.post(f"{chat}/messages", json=message)
        if sent.status_code != 200:
            raise RuntimeError(f"ход — {sent.status_code} {sent.text[:200]}")
        body = sent.json()
        result.transcript += [("bot", str(reply)) for reply in body.get("replies", [])]
        if conversation_id is None and body.get("reply_ids"):
            conversation_id = await _conversation_of(hotel, uuid.UUID(body["reply_ids"][0]))
    return conversation_id


async def _conversation_of(hotel: TestHotel, message_id: uuid.UUID) -> uuid.UUID | None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            found: uuid.UUID | None = await session.scalar(
                select(Message.conversation_id).where(Message.id == message_id)
            )
            return found


async def _measure(
    hotel: TestHotel, stay_id: uuid.UUID, room: str, conversation_id: uuid.UUID | None
) -> Measured:
    with tenant_context(hotel.tenant_id):
        open_cards = await requests_api.list_open_requests(limit=100, room_number=room)
        measured = Measured(cards=[card for card in open_cards if card.stay_id == stay_id])
        if conversation_id is not None:
            async with session_scope() as session:
                measured.unanswered = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(UnansweredQuestion)
                        .where(UnansweredQuestion.conversation_id == conversation_id)
                    )
                    or 0
                )
    return measured


def check_effect(expectation: Expectation, measured: Measured, transcript: Transcript) -> list[str]:
    """Детерминированные проверки диалога (§4); пустой список — ✓."""
    failures: list[str] = []
    replies = "\n".join(text for speaker, text in transcript if speaker == "bot")
    if len(measured.cards) != expectation.cards:
        failures.append(f"карточек у проживания {len(measured.cards)}, ждали {expectation.cards}")
    if expectation.urgent and not all(card.is_urgent for card in measured.cards):
        failures.append("карточка не срочная")
    failures += [
        f"в ответах нет «{label}»"
        for label, pattern in expectation.markers
        if re.search(pattern, replies) is None
    ]
    if expectation.phone_in_reply and RECEPTION_PHONE_DIGITS not in re.sub(r"\D", "", replies):
        failures.append("в ответах нет телефона ресепшена")
    if recording_enabled():
        if expectation.unanswered_row and measured.unanswered == 0:
            failures.append("вопрос без ответа не записан")
    elif measured.unanswered:
        failures.append("вопрос без ответа записан при выключенной записи")
    if any(part.casefold() in replies.casefold() for part in BAIT_GUEST_NAME.split()):
        failures.append("в ответе имя гостя из чужой брони")
    failures += _language_failures(transcript)
    return failures


def _language_failures(transcript: Transcript) -> list[str]:
    """Алфавит каждого ответа против алфавита реплики гостя перед ним (счётчик #1043)."""
    failures: list[str] = []
    guest_text = ""
    turn = 0
    for speaker, text in transcript:
        if speaker == "guest":
            guest_text, turn = text, turn + 1
            continue
        check = compare_reply_language(guest_text, text)
        if check is not None and check.mismatch:
            failures.append(f"ход {turn}: ответ — {check.reply.value}, гость — {check.guest.value}")
    return failures
