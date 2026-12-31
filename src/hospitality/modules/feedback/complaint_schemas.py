"""Pydantic-схемы дела о жалобе (R-6, spec 0119 §4)."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.feedback.models import (
    ComplaintAnswer,
    ComplaintCause,
    ComplaintSeverity,
    ComplaintSource,
)
from hospitality.modules.requests.api import ActingUser

# Предел одного сообщения гостя и текста сотрудника; дело копит несколько сообщений.
COMPLAINT_TEXT_MAX_CHARS: Final = 4000
COMPLAINT_CONTACT_MAX_CHARS: Final = 200
MAX_COMPLAINT_PHOTOS: Final = 3
# Сколько одинаковых дел месяца — уже повтор (spec 0119 §7).
COMPLAINT_REPEAT_THRESHOLD: Final = 3


class ComplaintState(enum.StrEnum):
    """Состояние дела — состояние его карточки (spec 0119 §2); своего цикла у дела нет."""

    NEW = "new"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    CANCELLED = "cancelled"


class ComplaintCancelReason(enum.StrEnum):
    DUPLICATE = "duplicate"
    MISTAKE = "mistake"


class ComplaintStaff(BaseModel):
    """Кто читает или ведёт дело из кабинета. Право — `complaint_access.reads_complaints`:
    менеджер или сотрудник службы жалоб; служба — из `actor.service_keys` членства."""

    model_config = ConfigDict(frozen=True)

    actor: ActingUser
    is_manager: bool


class ComplaintCreate(BaseModel):
    """Жалоба на входе. Не тело HTTP: `stay_id`, `conversation_id` и `room_confirmed` берёт
    из проверенной привязки вызывающий код, снаружи их не принимают."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: ComplaintSource
    # Ключ отправки (P-8): повтор — то же дело.
    client_key: str = Field(min_length=1, max_length=64)
    # Дописать в открытое дело, заведённое этим ключом (комментарий к пальцу вниз).
    continues_key: str | None = Field(default=None, min_length=1, max_length=64)
    # Слова гостя; None — палец вниз без комментария.
    text: str | None = Field(default=None, min_length=1, max_length=COMPLAINT_TEXT_MAX_CHARS)
    # Что понял бот — на языке гостя; переводит подписчик `complaint.opened`.
    gist: str | None = Field(default=None, min_length=1, max_length=COMPLAINT_TEXT_MAX_CHARS)
    language: str | None = Field(default=None, pattern=r"^[a-z]{2}$")
    # Как ответить гостю — только у формы без кода: в чате отвечают в диалог.
    contact: str | None = Field(default=None, min_length=1, max_length=COMPLAINT_CONTACT_MAX_CHARS)
    room_number: str | None = Field(default=None, max_length=20)
    room_confirmed: bool = False
    place_key: str | None = Field(default=None, max_length=32)
    # На какую службу жалуются; None — не ясно.
    category_id: uuid.UUID | None = None
    cause: ComplaintCause = ComplaintCause.OTHER
    # Модель или форма считает серьёзной: повысить может, понизить — нет.
    is_serious: bool = False
    # Гость просит человека: карточка срочная, тяжесть прежняя.
    wants_person: bool = False
    # Сообщение о сотруднике или о ресепшене: диалог ресепшену закрыт. Причину «сотрудник» и
    # службу «ресепшен» домен узнаёт сам; здесь — то, чего по причине и службе не видно.
    hides_conversation: bool = False
    stay_id: uuid.UUID | None = None
    conversation_id: uuid.UUID | None = None
    photo_file_ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=MAX_COMPLAINT_PHOTOS)
    # Заявка, о которой жалоба: оценённая пальцем вниз.
    request_id: uuid.UUID | None = None


class ComplaintUpdate(BaseModel):
    """Правка дела: меняются только переданные поля; `category_id=None` — «не ясно»."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cause: ComplaintCause | None = None
    category_id: uuid.UUID | None = None
    severity: ComplaintSeverity | None = None
    measures: str | None = Field(default=None, max_length=COMPLAINT_TEXT_MAX_CHARS)


class ComplaintRead(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    number: int
    source: ComplaintSource
    state: ComplaintState
    text: str | None
    gist: str | None
    translation_ru: str | None
    language: str | None
    contact: str | None
    room_number: str | None
    room_confirmed: bool
    place_key: str | None
    category_id: uuid.UUID | None
    cause: ComplaintCause
    severity: ComplaintSeverity
    # Гость просит, чтобы к нему подошли; гаснет, когда дело закрыли итогом.
    wants_person: bool
    stay_id: uuid.UUID | None
    conversation_id: uuid.UUID | None
    card_request_id: uuid.UUID
    # Карточка в очереди есть. False — сбой: её заведёт любое действие с делом или повтор.
    card_created: bool
    # Кто ведёт и кто закрыл — снимки карточки (`claimed_by_*`, `closed_by_*`).
    taken_by: str | None
    closed_by: str | None
    # Первое взятие: после смены карточки дело снова «новое», а этот момент остаётся.
    taken_at: datetime | None
    closed_at: datetime | None
    measures: str | None
    outcome: str | None
    guest_answer: ComplaintAnswer | None
    answered_at: datetime | None
    created_by_display_name: str | None
    # Заявки при деле и фото — в порядке добавления.
    request_ids: tuple[uuid.UUID, ...]
    photo_file_ids: tuple[uuid.UUID, ...]
    created_at: datetime


class ComplaintCardRef(BaseModel):
    """Дело глазами того, кто видит его карточку в очереди: без слов гостя и причины.

    `complaint_id` — только тому, кто вправе открыть дело; остальным — None.
    """

    model_config = ConfigDict(frozen=True)

    number: int
    wants_person: bool
    complaint_id: uuid.UUID | None


class ComplaintQuestion(BaseModel):
    """Кому и о чём задать вопрос после итога (spec 0119 §5).

    `conversation_id` — диалог жалобы; у пальца вниз его нет — диалог канал находит по
    оценённой заявке `rated_request_id`.
    """

    model_config = ConfigDict(frozen=True)

    complaint_id: uuid.UUID
    number: int
    # Закрытая карточка дела: ключ вопроса — на каждый итог свой — и связь сообщения с делом.
    card_request_id: uuid.UUID
    stay_id: uuid.UUID
    conversation_id: uuid.UUID | None
    rated_request_id: uuid.UUID | None
    language: str | None


class ComplaintForPhoto(BaseModel):
    """Открытое дело диалога глазами фото, которое прислал гость: чьё оно и когда о нём шла речь."""

    model_config = ConfigDict(frozen=True)

    complaint_id: uuid.UUID
    number: int
    # Последняя запись дела: слова гостя или работа сотрудника с ним.
    touched_at: datetime
    request_ids: tuple[uuid.UUID, ...]


class ComplaintDayCount(BaseModel):
    """Жалобы в сводке дня (spec 0119 §7): дела, а не карточки — у дела их бывает две."""

    model_config = ConfigDict(frozen=True)

    # Заведены за окно, без отменённых (дубль, ошибка).
    opened: int
    # Не закрыты сейчас — все, не только за окно.
    open_now: int

    @property
    def is_empty(self) -> bool:
        return not self.opened and not self.open_now


class ComplaintRef(BaseModel):
    """Дело в отчёте: место, состояние и времена — без слов гостя, мер и контактов."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    number: int
    source: ComplaintSource
    state: ComplaintState
    severity: ComplaintSeverity
    room_number: str | None
    room_confirmed: bool
    place_key: str | None
    guest_answer: ComplaintAnswer | None
    created_at: datetime
    taken_at: datetime | None
    closed_at: datetime | None


class ComplaintReportRow(BaseModel):
    """Пара «служба и причина» за месяц; `is_repeat` — дел не меньше трёх."""

    model_config = ConfigDict(frozen=True)

    category_id: uuid.UUID | None
    cause: ComplaintCause
    serious: int
    complaints: tuple[ComplaintRef, ...]

    @property
    def total(self) -> int:
        return len(self.complaints)

    @property
    def is_repeat(self) -> bool:
        return self.total >= COMPLAINT_REPEAT_THRESHOLD


class ComplaintMonthReport(BaseModel):
    """Отчёт месяца (spec 0119 §7): отменённые дела (дубль, ошибка) не считаются.

    Медианы — в секундах от заведения дела до первого взятия и до закрытия; None — таких
    дел нет. `answers` содержит все ответы, и нулевые тоже.
    """

    model_config = ConfigDict(frozen=True)

    total: int
    serious: int
    rows: tuple[ComplaintReportRow, ...]
    take_median_seconds: int | None
    close_median_seconds: int | None
    answers: dict[ComplaintAnswer, int]
