"""Схемы модуля billing — границы модуля (P-7, spec 0097 §3).

`UsageCounts` модуль не считает, а получает от вызывающего (`tools/billing_usage.py`): числа
считают их владельцы, и часть из них в слоях, которых доменный модуль не видит (§5.1).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hospitality.modules.billing.models import StatementMarkKind
from hospitality.platform.hotel_rooms import MAX_HOTEL_ROOMS

NOTE_MAX_CHARS: Final = 200
CURRENCY_PATTERN: Final = r"^[A-Z]{3}$"

Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
UsdAmount = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
Note = Annotated[str, Field(min_length=1, max_length=NOTE_MAX_CHARS)]


def clean_note(value: str | None) -> str | None:
    """Заметка или причина оператора: без крайних пробелов, пустая — `None`.

    Длиннее `NOTE_MAX_CHARS` — `ValueError`: команда покажет его текст оператору.
    """
    cleaned = (value or "").strip()
    if len(cleaned) > NOTE_MAX_CHARS:
        raise ValueError(f"заметка длиннее {NOTE_MAX_CHARS} знаков")
    return cleaned or None


class BillingPlanCreate(BaseModel):
    """Тариф отеля (§2.2, ADR-029). Числа договора пилота — вне репозитория."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    starts_on: date
    currency: str = Field(pattern=CURRENCY_PATTERN)
    room_count: int = Field(ge=0, le=MAX_HOTEL_ROOMS)
    price_per_room: Money
    included_llm_usd: UsdAmount
    price_per_extra_llm_usd: Money
    included_stays: int = Field(default=0, ge=0)
    price_per_stay: Money = Decimal(0)
    note: Note | None = None

    @field_validator("starts_on")
    @classmethod
    def _first_of_month(cls, value: date) -> date:
        """Тариф действует целыми месяцами: половина месяца по двум тарифам — спор."""
        if value.day != 1:
            raise ValueError("тариф начинается с первого числа месяца")
        return value


class BillingPlanRead(BillingPlanCreate):
    model_config = ConfigDict(extra="forbid", frozen=True, from_attributes=True)

    id: uuid.UUID
    created_at: datetime


class UsageCounts(BaseModel):
    """Счётчики отеля за месяц (§2.1); окно — UTC-границы месяца отеля."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    period_start: datetime
    period_end: datetime
    stays: int = Field(ge=0)
    guest_dialogues: int = Field(ge=0)
    requests: int = Field(ge=0)
    staff_accounts: int = Field(ge=0)
    # Назначение вызова модели (ADR-024 §1) → USD за окно; итог — `llm_usd`.
    llm_usd_by_purpose: dict[str, Annotated[Decimal, Field(ge=0)]]

    @property
    def llm_usd(self) -> Decimal:
        return sum(self.llm_usd_by_purpose.values(), Decimal(0))


class StatementLine(BaseModel):
    """Строка ведомости: количество × цена = сумма (до сотых, половина — вверх)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal


class StatementMarkRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, from_attributes=True)

    kind: StatementMarkKind
    note: str | None
    marked_at: datetime


class StatementRead(BaseModel):
    """Одна редакция ведомости месяца с её отметками (§2.3–2.4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: uuid.UUID
    month: date
    revision: int
    usage: UsageCounts
    tariff: BillingPlanRead
    lines: list[StatementLine]
    total: Decimal
    currency: str
    reason: str | None
    composed_at: datetime
    marks: list[StatementMarkRead]

    def marked_at(self, kind: StatementMarkKind) -> datetime | None:
        """Когда поставлена отметка этого вида; `None` — не поставлена."""
        return next((mark.marked_at for mark in self.marks if mark.kind is kind), None)
