"""Схемы границ ленты запроса, записей общения, объединения и подсказки дубля (spec 0098 §7, Н-4).

Строка ленты — плоская: вид и поля, которые у этого вида есть. Надписи собирает кабинет
(`staff_portal/sales_timeline.py`) — его списки статусов, источников и шагов, а не второй
экземпляр здесь.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.sales.client_models import ClientKind
from hospitality.modules.sales.mail_models import DeliveryState, MessageDirection
from hospitality.modules.sales.models import InquirySource, InquiryStatus
from hospitality.modules.sales.money_models import ReceiptDirection, ReceiptSource
from hospitality.modules.sales.quote_models import QuoteStatus
from hospitality.modules.sales.timeline_models import NoteKind


class NoteCreate(BaseModel):
    """«Записать»: звонок, встреча или показ — когда (без времени — сейчас, у прошлого дня —
    полдень), с кем (контакт клиента или словами), о чём, что обещали и к какому сроку.
    Обещание со сроком становится задачей записавшему (§8)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: NoteKind
    happened_on: date
    happened_time: time | None = None
    contact_id: uuid.UUID | None = None
    with_whom: str | None = Field(default=None, max_length=255)
    about: str = Field(min_length=1, max_length=4000)
    promise: str | None = Field(default=None, max_length=500)
    promise_due_on: date | None = None
    promise_due_time: time | None = None

    @model_validator(mode="after")
    def _promise_has_text(self) -> Self:
        if (self.promise_due_on is not None or self.promise_due_time is not None) and not (
            self.promise
        ):
            raise ValueError("promise due date needs the promise text")
        if self.promise_due_time is not None and self.promise_due_on is None:
            raise ValueError("promise time needs the promise day")
        return self


class NoteRead(BaseModel):
    """Запись общения; тексты — NULL после срока хранения или стирания (`anonymized`)."""

    id: uuid.UUID
    kind: NoteKind
    happened_at: datetime
    contact_id: uuid.UUID | None
    with_whom: str | None
    about: str | None
    promise: str | None
    promise_task_id: uuid.UUID | None
    created_by_user_id: uuid.UUID
    on_behalf_of_user_id: uuid.UUID | None
    anonymized: bool


class TimelineKind(enum.StrEnum):
    """Вид строки ленты — из какой части раздела она пришла."""

    RECEIVED = "received"
    STATUS = "status"
    HANDOVER = "handover"
    MILESTONE = "milestone"
    LETTER = "letter"
    MOVE = "move"
    NOTE = "note"
    TASK = "task"
    TASK_DONE = "task_done"
    QUOTE = "quote"
    ROOMING = "rooming"
    SHEET = "sheet"
    RECEIPT = "receipt"
    PAYMENT_CONFIRMED = "payment_confirmed"
    MERGE = "merge"


class QuoteEvent(enum.StrEnum):
    """Шаг версии предложения, у которого есть время (spec 0106 §4)."""

    CREATED = "created"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    RETURNED = "returned"
    SENT = "sent"
    ANSWERED = "answered"


class TimelineEntry(BaseModel):
    """Строка ленты: когда, кто и «за кого», вид и его поля. Пустые поля — не этого вида."""

    kind: TimelineKind
    at: datetime
    user_id: uuid.UUID | None = None
    on_behalf_of_user_id: uuid.UUID | None = None
    source: InquirySource | None = None
    from_status: InquiryStatus | None = None
    to_status: InquiryStatus | None = None
    lost_reason: str | None = None
    from_user_id: uuid.UUID | None = None
    to_user_id: uuid.UUID | None = None
    text: str | None = None
    milestone_key: str | None = None
    milestone_value: str | None = None
    message_id: uuid.UUID | None = None
    direction: MessageDirection | None = None
    delivery: DeliveryState | None = None
    other_inquiry_id: uuid.UUID | None = None
    other_inquiry_number: int | None = None
    note: NoteRead | None = None
    task_id: uuid.UUID | None = None
    due_at: datetime | None = None
    version: int | None = None
    quote_event: QuoteEvent | None = None
    quote_status: QuoteStatus | None = None
    rows_count: int | None = None
    amount: Decimal | None = None
    receipt_direction: ReceiptDirection | None = None
    receipt_source: ReceiptSource | None = None
    # Перенос письма и объединение: строка ушла из этого запроса в другой (иначе — пришла сюда).
    away: bool = False
    moved: dict[str, int] = {}


class Timeline(BaseModel):
    """Лента запроса — новые сверху."""

    inquiry_id: uuid.UUID
    entries: list[TimelineEntry]


class MergeResult(BaseModel):
    """Итог объединения: что осталось, что ушло и сколько строк каждой таблицы перенесено."""

    kept_id: uuid.UUID
    merged_id: uuid.UUID
    moved: dict[str, int]


class DuplicateReason(enum.StrEnum):
    """Почему программа считает запись возможным дублем (§7)."""

    SAME_BIN = "same_bin"
    SAME_EMAIL = "same_email"
    SAME_PHONE = "same_phone"
    SAME_CLIENT_DATES = "same_client_dates"


class InquiryDuplicate(BaseModel):
    """Открытый запрос того же клиента с заездом ±1 день — «Объединить с П-{n}»."""

    id: uuid.UUID
    number: int
    status: InquiryStatus
    check_in: date | None
    check_out: date | None
    rooms_count: int | None
    manager_user_id: uuid.UUID | None
    received_at: datetime
    reasons: list[DuplicateReason]

    @property
    def label(self) -> str:
        return f"П-{self.number}"


class ClientDuplicate(BaseModel):
    """Другая карточка клиента с тем же БИН/ИИН, почтой или телефоном контакта."""

    id: uuid.UUID
    kind: ClientKind
    name: str
    bin_iin: str | None
    reasons: list[DuplicateReason]
