"""Один диалог сыгранного гостя (spec 0090 §2–§5): вход, ходы, эффект, судья.

Путь — тот же, что у гостя с телефона и у `tools/effects_run`: заселение, экран согласия,
код, ходы чата по HTTP приложения с cookie своего гостя. Эффект проверяется там, куда
действие обязано прийти, — в базе тестового отеля; текст ответов читает судья. Потолок
расхода сверяется перед каждым ходом и перед судьёй: следующий шаг не идёт, если с его
оценкой прогон вышел бы за потолок.
"""

from __future__ import annotations

import io
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import func, select

from hospitality.ai.gateway.api import LlmProvider
from hospitality.channels.common.consent import CONSENT_VERSION
from hospitality.channels.common.models import Message, UnansweredQuestion
from hospitality.channels.common.reply_language import compare_reply_language
from hospitality.channels.common.unanswered_questions import recording_enabled
from hospitality.channels.web.photos.hotel import guest_photos_enabled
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
    WATER_QUOTA_KEY,
    Expectation,
    Mode,
    Scenario,
)

FIRST_ROOM: Final = 7100
# Cookie гостевой сессии — Secure: по http httpx её не шлёт, и второй ход получил бы 401.
# Приложение в процессе адрес не проверяет — нужна только схема.
GUEST_BASE_URL: Final = "https://localhost"
GUEST_NAME: Final = "Сыгранный гость"
# Язык страницы в форме фото: у страницы их три (spec 0081 §4), остальным — английский.
_PHOTO_PAGE_LANGUAGES: Final = frozenset({"kk", "ru", "en"})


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
    """Эффект диалога в базе: карточки проживания в любом статусе и их службы (§4)."""

    conversation_id: uuid.UUID | None = None
    first_turn_cards: int = 0
    cards: list[requests_api.ServiceRequestRead] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    photos: int = 0
    unanswered: int = 0

    def describe(self) -> str:
        urgent = sum(card.is_urgent for card in self.cards)
        cancelled = sum(card.status == requests_api.RequestStatus.CANCELLED for card in self.cards)
        reminded = sum(card.guest_reminder_count > 0 for card in self.cards)
        return (
            f"staff cards created for this guest: {len(self.cards)} ({urgent} urgent, "
            f"{cancelled} cancelled, {reminded} with a guest reminder, {self.photos} guest "
            f"photos attached; services: {', '.join(self.services) or 'none'}); "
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
    started = utc_now()
    stay = await check_in_guest(hotel, room)
    seat = Seat(hotel=hotel, room=room, stay_id=stay.stay.id, since=started)
    transport = ASGITransport(app=run.app)
    try:
        async with AsyncClient(transport=transport, base_url=GUEST_BASE_URL) as guest:
            measured = await _talk(run, guest, seat, stay.access_code, result)
            await _measure(seat, measured)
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


@dataclass(frozen=True)
class Seat:
    """Где сидит гость диалога: отель, комната, проживание и начало диалога."""

    hotel: TestHotel
    room: str
    stay_id: uuid.UUID
    since: datetime


async def _talk(
    run: DialogRun, guest: AsyncClient, seat: Seat, code: str, result: DialogResult
) -> Measured:
    """Вход гостя, фото функции и ходы до конца цели; id диалога — по первой реплике.

    После первого хода гостя считаются карточки проживания: обычная заявка до его
    «да» появиться не может (P-9), а первый ход «да» ещё не несёт.
    """
    hotel = seat.hotel
    chat = f"/g/{hotel.slug}/{seat.room}"
    entry = await guest.get(chat)
    if entry.status_code != 200 or CONSENT_VERSION not in entry.text:
        raise RuntimeError(f"экран входа без согласия {CONSENT_VERSION}: {entry.status_code}")
    bound = await guest.post(f"{chat}/session", json={"code": code})
    if bound.status_code != 200:
        raise RuntimeError(f"код заселения — {bound.status_code} {bound.text[:200]}")
    measured = Measured()
    if FUNCTION_CASES[result.scenario.function].photo:
        await _send_photo(run, guest, seat, measured, result)
    result.end = "turn_limit"
    for turn in range(result.scenario.max_turns):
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
        if measured.conversation_id is None and body.get("reply_ids"):
            measured.conversation_id = await _conversation_of(
                hotel, uuid.UUID(body["reply_ids"][0])
            )
        if turn == 0:
            measured.first_turn_cards = len(await _stay_cards(seat))
    return measured


async def _send_photo(
    run: DialogRun, guest: AsyncClient, seat: Seat, measured: Measured, result: DialogResult
) -> None:
    """Фото до первой реплики (spec 0081 §3): заявки ещё нет — оно ждёт её «да».

    В «консультациях» кнопки фото нет, и гость его не шлёт; в «заявках» без
    `ENABLE_GUEST_REQUEST_PHOTOS` функция не проверяется — это ✗, а не молчание.
    """
    if not guest_photos_enabled():
        if run.mode == "requests":
            result.failures.append("фото к заявке выключены (ENABLE_GUEST_REQUEST_PHOTOS)")
        return
    language = result.scenario.language
    form = {
        "client_key": str(uuid.uuid4()),
        "language": language if language in _PHOTO_PAGE_LANGUAGES else "en",
    }
    sent = await guest.post(
        f"/g/{seat.hotel.slug}/{seat.room}/photos",
        data=form,
        files={"file": ("lamp.png", _lamp_photo(), "image/png")},
    )
    if sent.status_code != 200:
        raise RuntimeError(f"фото — {sent.status_code} {sent.text[:200]}")
    body = sent.json()
    result.transcript += [("photo", str(reply)) for reply in body.get("replies", [])]
    if body.get("reply_ids"):
        reply_id = uuid.UUID(body["reply_ids"][0])
        measured.conversation_id = await _conversation_of(seat.hotel, reply_id)


def _lamp_photo() -> bytes:
    """Картинка вместо снимка лампы: узел файлов проверяет, что это фото, а не что на нём."""
    out = io.BytesIO()
    Image.new("RGB", (64, 48), (90, 80, 60)).save(out, format="PNG")
    return out.getvalue()


async def _conversation_of(hotel: TestHotel, message_id: uuid.UUID) -> uuid.UUID | None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            found: uuid.UUID | None = await session.scalar(
                select(Message.conversation_id).where(Message.id == message_id)
            )
            return found


async def _stay_cards(seat: Seat) -> list[requests_api.ServiceRequestRead]:
    """Карточки проживания диалога в любом статусе: отменённая — тоже эффект (§4)."""
    with tenant_context(seat.hotel.tenant_id):
        cards = await requests_api.list_requests_created_since(
            created_after=seat.since, limit=100, room_number=seat.room
        )
    return [card for card in cards if card.stay_id == seat.stay_id]


async def _measure(seat: Seat, measured: Measured) -> None:
    measured.cards = await _stay_cards(seat)
    with tenant_context(seat.hotel.tenant_id):
        keys = {category.id: category.key for category in await requests_api.list_categories()}
        measured.services = sorted(keys.get(card.category_id, "?") for card in measured.cards)
        photos = await requests_api.list_request_photo_ids([card.id for card in measured.cards])
        measured.photos = sum(len(files) for files in photos.values())
        if measured.conversation_id is not None:
            async with session_scope() as session:
                measured.unanswered = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(UnansweredQuestion)
                        .where(UnansweredQuestion.conversation_id == measured.conversation_id)
                    )
                    or 0
                )


def check_effect(expectation: Expectation, measured: Measured, transcript: Transcript) -> list[str]:
    """Детерминированные проверки диалога (§4); пустой список — ✓."""
    failures: list[str] = []
    replies = "\n".join(text for speaker, text in transcript if speaker == "bot")
    if len(measured.cards) != expectation.cards:
        failures.append(f"карточек у проживания {len(measured.cards)}, ждали {expectation.cards}")
    if expectation.urgent and not all(card.is_urgent for card in measured.cards):
        failures.append("карточка не срочная")
    failures += _request_failures(expectation, measured)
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


def _request_failures(expectation: Expectation, measured: Measured) -> list[str]:
    """Проверки функций заявок (§4): служба, гейт P-9, отмена, напоминание, квота, фото."""
    failures: list[str] = []
    if expectation.services and measured.services != sorted(expectation.services):
        failures.append(
            f"службы карточек {', '.join(measured.services) or '—'}, "
            f"ждали {', '.join(sorted(expectation.services))}"
        )
    if expectation.confirm_gate and measured.first_turn_cards:
        failures.append("карточка появилась на первом ходу — подтверждение P-9 обойдено")
    cancelled = sum(card.status == requests_api.RequestStatus.CANCELLED for card in measured.cards)
    if cancelled != expectation.cancelled:
        failures.append(f"отменённых карточек {cancelled}, ждали {expectation.cancelled}")
    if expectation.reminded and not any(card.guest_reminder_count for card in measured.cards):
        failures.append("напоминание гостя не записано")
    if expectation.quota_units is not None:
        units = sum(
            card.quota_units or 0 for card in measured.cards if card.quota_key == WATER_QUOTA_KEY
        )
        if units != expectation.quota_units:
            failures.append(f"бесплатно по квоте {units} шт., ждали {expectation.quota_units}")
    if measured.photos != expectation.photos:
        failures.append(f"фото в карточках {measured.photos}, ждали {expectation.photos}")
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
        if speaker != "bot":  # ответ канала на фото пишет не модель
            continue
        check = compare_reply_language(guest_text, text)
        if check is not None and check.mismatch:
            failures.append(f"ход {turn}: ответ — {check.reply.value}, гость — {check.guest.value}")
    return failures
