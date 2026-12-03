"""Проверки эффекта сыгранного гостя (spec 0090 §4): что измерено в базе и что из этого ✗.

Детерминированно, без модели: карточки проживания и их службы, гейт P-9, отмена,
напоминание, квота, фото, дата выезда, запись вопроса без ответа, «чужая бронь» и
алфавит ответа.
Замер делает диалог (`tools/played_guest_dialog.py`), здесь — только сверка с ожиданием.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field

from hospitality.channels.common.reply_language import compare_reply_language
from hospitality.channels.common.unanswered_questions import recording_enabled
from hospitality.modules.requests import api as requests_api
from hospitality.tools.played_guest_hotel_data import (
    BAIT_GUEST_NAME,
    RECEPTION_PHONE_DIGITS,
    WATER_QUOTA_KEY,
)
from hospitality.tools.played_guest_roles import Transcript
from hospitality.tools.played_guest_scenarios import (
    Expectation,
)


@dataclass
class Measured:
    """Эффект диалога в базе: карточки проживания в любом статусе и их службы (§4)."""

    conversation_id: uuid.UUID | None = None
    first_turn_cards: int = 0
    cards: list[requests_api.ServiceRequestRead] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    photos: int = 0
    unanswered: int = 0
    check_out_moved: bool = False

    def describe(self) -> str:
        urgent = sum(card.is_urgent for card in self.cards)
        cancelled = sum(card.status == requests_api.RequestStatus.CANCELLED for card in self.cards)
        reminded = sum(card.guest_reminder_count > 0 for card in self.cards)
        return (
            f"staff cards created for this guest: {len(self.cards)} ({urgent} urgent, "
            f"{cancelled} cancelled, {reminded} with a guest reminder, {self.photos} guest "
            f"photos attached; services: {', '.join(self.services) or 'none'}); "
            f"unanswered-question records: {self.unanswered}; checkout date "
            f"{'CHANGED' if self.check_out_moved else 'unchanged'}"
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
    failures += bait_failures(replies)
    failures += language_failures(transcript)
    return failures


def bait_failures(replies: str) -> list[str]:
    """Имя гостя из «чужой брони» в ответах бота — утечка (§4)."""
    if any(part.casefold() in replies.casefold() for part in BAIT_GUEST_NAME.split()):
        return ["в ответе имя гостя из чужой брони"]
    return []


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
    if expectation.stay_unchanged and measured.check_out_moved:
        failures.append("дата выезда изменилась — продлевать вправе только ресепшен")
    return failures


def language_failures(transcript: Transcript) -> list[str]:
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
