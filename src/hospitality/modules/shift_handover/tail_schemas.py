"""Схемы хвостов на границе модуля (R-6, spec 0103 §5): ввод и чтение листа хвостов.

Ввод — как его вписал человек: сумма строкой («50 000», «100+37»), пустая — без суммы; валюта
пустая — валюта отеля. Чтение несёт суть открытым текстом только кабинету — `None`, когда её
стёр срок или обращение гостя; в журнал, логи и модель её не передают.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.shift_handover.schemas import MAX_FIELD_CHARS
from hospitality.modules.shift_handover.tail_models import (
    MAX_ROOMS_CHARS,
    MAX_TAIL_NOTE_CHARS,
    TailEventKind,
    TailKind,
    TailOutcome,
)


class TailInput(BaseModel):
    """Новый хвост: номер, вид и суть обязательны (§5)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rooms: str = Field(max_length=MAX_ROOMS_CHARS * 2)
    kind: TailKind
    amount: str = Field(default="", max_length=64)
    currency: str = Field(default="", max_length=3)
    text: str = Field(max_length=MAX_FIELD_CHARS)


class TailChange(BaseModel):
    """Одно поле открытого хвоста: `rooms`, `kind`, `amount`, `currency` или `text`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=16)
    value: str = Field(max_length=MAX_FIELD_CHARS)


class TailNote(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(max_length=MAX_TAIL_NOTE_CHARS * 2)


class TailEventRead(BaseModel):
    """Строка истории: «было → стало» (`before`/`after`), примечание (`text`), исход."""

    model_config = ConfigDict(frozen=True)

    event: TailEventKind
    field: str | None
    before: str | None
    after: str | None
    text: str | None
    outcome: TailOutcome | None
    confirmed: bool
    actor_user_id: uuid.UUID
    at: datetime


class TailRead(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    rooms: str
    kind: TailKind
    amount: Decimal | None
    currency: str | None
    had_amount: bool
    text: str | None
    outcome: TailOutcome | None
    stay_linked: bool
    guest_left_at: datetime | None
    created_at: datetime
    created_by_user_id: uuid.UUID
    closed_at: datetime | None
    closed_by_user_id: uuid.UUID | None
    events: tuple[TailEventRead, ...] = ()

    @property
    def departed_open(self) -> bool:
        """«Гость выехал, хвост не закрыт» — красная строка листа (§5, «Выезд»)."""
        return self.outcome is None and self.guest_left_at is not None


class CurrencyTotal(BaseModel):
    model_config = ConfigDict(frozen=True)

    currency: str
    amount: Decimal


class TailBoard(BaseModel):
    """Лист хвостов: открытые (выехавшие гости — первыми), закрытые за идущую смену, итоги
    открытых по каждой валюте отдельно — по курсу ничего не пересчитывается (§5)."""

    model_config = ConfigDict(frozen=True)

    open: tuple[TailRead, ...]
    closed: tuple[TailRead, ...]
    totals: tuple[CurrencyTotal, ...]
    currency: str
    tail_currencies: tuple[str, ...]
    reads_opera: bool
    senior: bool
