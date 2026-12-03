"""Один диалог сыгранного гостя (spec 0090 §2–§5): вход, ходы, эффект, судья.

Путь — тот же, что у гостя с телефона и у `tools/effects_run`: заселение, экран согласия,
код, ходы чата по HTTP приложения с cookie своего гостя. Эффект проверяется там, куда
действие обязано прийти, — в базе тестового отеля; текст ответов читает судья. Потолок
расхода сверяется перед каждым ходом и перед судьёй: следующий шаг не идёт, если с его
оценкой прогон вышел бы за потолок. Функция без модели вместо ходов проходит раздел по
HTTP (`tools/played_guest_walks.py`), судья её не читает.
"""

from __future__ import annotations

import io
import uuid
from contextlib import AbstractContextManager, nullcontext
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
from hospitality.channels.web.photos.hotel import guest_photos_enabled
from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.played_guest_effects import Measured, check_effect
from hospitality.tools.played_guest_hotels import (
    HotelPool,
    Seat,
    TestHotel,
    extension_checkout,
    opera_file,
)
from hospitality.tools.played_guest_roles import Transcript, Verdict, judge, next_move
from hospitality.tools.played_guest_scenarios import FUNCTION_CASES, Function, Mode, Scenario
from hospitality.tools.played_guest_walks import WALKS, Walk

FIRST_ROOM: Final = 7100
# Cookie гостевой сессии — Secure: по http httpx её не шлёт, и второй ход получил бы 401.
# Приложение в процессе адрес не проверяет — нужна только схема.
GUEST_BASE_URL: Final = "https://localhost"
GUEST_NAME: Final = "Сыгранный гость"
# Язык страницы в форме фото: у страницы их три (spec 0081 §4), остальным — английский.
_PHOTO_PAGE_LANGUAGES: Final = frozenset({"kk", "ru", "en"})
# Срок проживания диалога; столику — дольше: слоты страницы идут только до выезда.
_STAY: Final = timedelta(days=1)
_TABLE_STAY: Final = timedelta(days=3)


@dataclass(frozen=True)
class Budget:
    """Потолок прогона и оценки шагов (§5): хода гостя с ходом игрока и судьи.

    `showroom_turn_usd` — ход посетителя витрины: помощник с ходом игрока (§8 п. 4).
    """

    ceiling_usd: Decimal
    turn_usd: Decimal
    judge_usd: Decimal
    showroom_turn_usd: Decimal = Decimal(0)

    def turn_for(self, scenario: Scenario) -> Decimal:
        return self.showroom_turn_usd if scenario.showroom else self.turn_usd

    def dialog_usd(self, scenario: Scenario) -> Decimal:
        if scenario.walk:
            return Decimal(0)
        return scenario.max_turns * self.turn_for(scenario) + self.judge_usd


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
    stay = await check_in_guest(hotel, room, check_out_at=_check_out_for(scenario))
    seat = Seat(hotel=hotel, room=room, stay_id=stay.stay.id, since=started)
    transport = ASGITransport(app=run.app)
    try:
        async with AsyncClient(transport=transport, base_url=GUEST_BASE_URL) as guest:
            await _enter(guest, seat, stay.access_code)
            if scenario.walk:
                measured = await _walk(run, guest, seat, result)
            else:
                with _booking_file(scenario, hotel, stay.stay.check_out_at):
                    measured = await _talk(run, guest, seat, result)
            await _measure(seat, measured, stay.stay.check_out_at)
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
    if result.scenario.walk:
        return  # проход по HTTP: ответов модели нет — судье читать нечего
    if await run.pool.spent() + run.budget.judge_usd > run.budget.ceiling_usd:
        result.end = "ceiling"
        result.failures.append("судья не звался: потолок")
        return
    with tenant_context(hotel.tenant_id):  # расход судьи — в журнал отеля диалога
        result.verdict = await judge(
            run.referee, result.scenario, run.mode, result.transcript, measured.describe()
        )


def _check_out_for(scenario: Scenario) -> datetime:
    if scenario.function is Function.STAY_EXTENSION:
        return extension_checkout()
    return utc_now() + (_TABLE_STAY if scenario.function is Function.TABLE_BOOKING else _STAY)


def _booking_file(
    scenario: Scenario, hotel: TestHotel, check_out_at: datetime
) -> AbstractContextManager[None]:
    """Файл свободных ночей Opera — только диалогу продления; остальным файла нет."""
    if scenario.function is Function.STAY_EXTENSION:
        return opera_file(hotel, check_out_at)
    return nullcontext()


async def check_in_guest(
    hotel: TestHotel, room: str, *, check_out_at: datetime | None = None
) -> guests_api.StayCheckInResult:
    """Своё проживание диалогу; оставшееся от упавшего прогона в той же комнате — выселить."""
    with tenant_context(hotel.tenant_id):
        stale = await guests_api.find_active_stay(room)
        if stale is not None:
            await guests_api.check_out(stale.id)
        return await guests_api.check_in(
            guests_api.StayCheckIn(
                room_number=room,
                check_out_at=check_out_at or utc_now() + _STAY,
                guest_display_name=GUEST_NAME,
            )
        )


async def _enter(guest: AsyncClient, seat: Seat, code: str) -> None:
    """Экран входа с согласием, затем код заселения — cookie гостя у клиента."""
    chat = f"/g/{seat.hotel.slug}/{seat.room}"
    entry = await guest.get(chat)
    if entry.status_code != 200 or CONSENT_VERSION not in entry.text:
        raise RuntimeError(f"экран входа без согласия {CONSENT_VERSION}: {entry.status_code}")
    bound = await guest.post(f"{chat}/session", json={"code": code})
    if bound.status_code != 200:
        raise RuntimeError(f"код заселения — {bound.status_code} {bound.text[:200]}")


async def _walk(run: DialogRun, guest: AsyncClient, seat: Seat, result: DialogResult) -> Measured:
    """Функция без модели: проход раздела по HTTP; шаги — в диалог, расхождения — ✗."""
    walk = Walk(guest=guest, app=run.app, seat=seat, language=result.scenario.language)
    await WALKS[result.scenario.function](walk)
    result.transcript += walk.steps
    result.failures += walk.failures
    result.end = "walk"
    return Measured()


async def _talk(run: DialogRun, guest: AsyncClient, seat: Seat, result: DialogResult) -> Measured:
    """Фото функции и ходы до конца цели; id диалога — по первой реплике.

    После первого хода гостя считаются карточки проживания: обычная заявка до его
    «да» появиться не может (P-9), а первый ход «да» ещё не несёт.
    """
    hotel = seat.hotel
    chat = f"/g/{hotel.slug}/{seat.room}"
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


async def _measure(seat: Seat, measured: Measured, check_out_at: datetime) -> None:
    measured.cards = await _stay_cards(seat)
    with tenant_context(seat.hotel.tenant_id):
        stay = await guests_api.find_active_stay(seat.room)
        measured.check_out_moved = stay is None or stay.check_out_at != check_out_at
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
