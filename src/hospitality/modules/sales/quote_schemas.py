"""Схемы границ коммерческого предложения (spec 0106 §3, §4, §7).

Строка — номера (`room`) или строка сметы (`event`); скидка — суммой, не процентом. Деньги —
`Decimal`, не float: предложение уходит клиенту и сверяется с 1С.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.sales.quote_models import EventLineKind, QuoteLineKind, QuoteStatus
from hospitality.modules.sales.schemas import MAX_ROOMS, Money

MAX_QUOTE_LINES: Final = 50

_Terms = Annotated[str, Field(max_length=2000)]
_Comment = Annotated[str, Field(min_length=1, max_length=500)]
_Quantity = Annotated[Decimal, Field(gt=0, max_digits=10, decimal_places=2)]

QUOTE_STATUS_LABELS: Final[dict[QuoteStatus, str]] = {
    QuoteStatus.DRAFT: "Черновик",
    QuoteStatus.PENDING: "На утверждении",
    QuoteStatus.APPROVED: "Утверждено",
    QuoteStatus.SENT: "Отправлено",
    QuoteStatus.ACCEPTED: "Принято клиентом",
    QuoteStatus.DECLINED: "Отклонено",
    QuoteStatus.EXPIRED: "Истекло",
    QuoteStatus.REPLACED: "Заменено версией {v}",
}


def _check_discount(price: Decimal | None, quantity: Decimal, discount: Decimal) -> None:
    if price is None and discount:
        raise ValueError("discount needs a price")
    if price is not None and discount > quantity * price:
        raise ValueError("discount cannot exceed the line amount")


class RoomLineInput(BaseModel):
    """Номера: тип, номеров, бесплатных, даты; `price` — тариф за ночь, None — не назван."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal[QuoteLineKind.ROOM] = QuoteLineKind.ROOM
    room_type: str = Field(min_length=1, max_length=63)
    rooms: int = Field(ge=1, le=MAX_ROOMS)
    comp_rooms: int = Field(default=0, ge=0, le=MAX_ROOMS)
    check_in: date
    check_out: date
    price: Money | None = None
    discount: Money = Decimal("0")
    included: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.check_out <= self.check_in:
            raise ValueError("check_out must be after check_in")
        if self.comp_rooms > self.rooms:
            raise ValueError("comp_rooms cannot exceed rooms")
        _check_discount(self.price, Decimal(self.paid_room_nights), self.discount)
        return self

    @property
    def nights(self) -> int:
        return (self.check_out - self.check_in).days

    @property
    def paid_room_nights(self) -> int:
        return (self.rooms - self.comp_rooms) * self.nights


class EventLineInput(BaseModel):
    """Строка сметы (spec 0099 §3); у сбора `price` — процент от суммы строк, без скидки."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal[QuoteLineKind.EVENT] = QuoteLineKind.EVENT
    event_kind: EventLineKind
    title: str = Field(min_length=1, max_length=120)
    quantity: _Quantity = Decimal("1")
    price: Money | None = None
    discount: Money = Decimal("0")

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.event_kind is EventLineKind.SERVICE_CHARGE:
            if self.price is not None and self.price > 100:
                raise ValueError("service charge is a percent, at most 100")
            if self.discount:
                raise ValueError("service charge has no discount")
            return self
        _check_discount(self.price, self.quantity, self.discount)
        return self


QuoteLineInput = Annotated[RoomLineInput | EventLineInput, Field(discriminator="kind")]


class QuoteDraftInput(BaseModel):
    """Черновик целиком: строки заменяются. Не переданные срок и условия остаются прежними,
    у новой версии — подсказки отеля (`quote_valid_days`, `quote_terms`)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    lines: list[QuoteLineInput] = Field(max_length=MAX_QUOTE_LINES)
    valid_until: date | None = None
    payment_terms: _Terms | None = None
    cancellation_terms: _Terms | None = None


class QuoteApproval(BaseModel):
    """«Утвердить»; комментарий обязателен, когда автор утверждает своё (§4)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    comment: _Comment | None = None


class QuoteReturn(BaseModel):
    """«Вернуть на доработку» — с комментарием."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    comment: _Comment


class QuoteAnswer(BaseModel):
    """«Клиент согласился» · «Клиент отказался»; основание — сообщение ленты или «по
    телефону» (spec 0098 §7): пока ленты нет (Н-4), основание — словами менеджера."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    accepted: bool
    basis: str = Field(min_length=1, max_length=255)


class QuoteLineRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    position: int
    kind: QuoteLineKind
    room_type: str | None
    rooms: int | None
    comp_rooms: int | None
    check_in: date | None
    check_out: date | None
    included: str | None
    event_kind: EventLineKind | None
    title: str | None
    quantity: Decimal | None
    price: Decimal | None
    discount: Decimal
    amount: Decimal | None

    @property
    def nights(self) -> int | None:
        if self.check_in is None or self.check_out is None:
            return None
        return (self.check_out - self.check_in).days


class MonthAmount(BaseModel):
    month: date  # первое число месяца, в котором ночь
    amount: Decimal


class QuoteChange(BaseModel):
    """Строка «Что изменилось против версии {v}»: что, было, стало (None — не было)."""

    field: str
    before: str | None
    after: str | None


class QuoteRead(BaseModel):
    """Версия глазами сотрудника: снимок, кто и когда вёл её по статусам, итог по строкам."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    inquiry_id: uuid.UUID
    inquiry_number: int
    version: int
    status: QuoteStatus
    valid_until: date
    payment_terms: str | None
    cancellation_terms: str | None
    prices_include_vat: bool
    total: Decimal
    needs_approval: bool | None
    created_by_user_id: uuid.UUID | None
    edited_by_user_id: uuid.UUID | None
    submitted_at: datetime | None
    approved_by_user_id: uuid.UUID | None
    approved_at: datetime | None
    approval_comment: str | None
    approved_by_author: bool
    returned_by_user_id: uuid.UUID | None
    returned_at: datetime | None
    return_comment: str | None
    sent_by_user_id: uuid.UUID | None
    sent_at: datetime | None
    sent_message_id: uuid.UUID | None
    answered_by_user_id: uuid.UUID | None
    answered_at: datetime | None
    answer_basis: str | None
    replaced_by_version: int | None
    created_at: datetime
    lines: list[QuoteLineRead] = []
    # Все строки с ценой — версию можно отправить на утверждение и клиенту.
    complete: bool = False
    by_month: list[MonthAmount] = []
    # «Что изменилось против версии {v−1}» — пусто у первой версии.
    changes: list[QuoteChange] = []

    @property
    def label(self) -> str:
        return f"КП П-{self.inquiry_number}/{self.version}"

    @property
    def status_label(self) -> str:
        return QUOTE_STATUS_LABELS[self.status].format(v=self.replaced_by_version)


class QuotePdf(BaseModel):
    """Файл «Скачать PDF»: имя, тип, байты."""

    filename: str
    content_type: str = "application/pdf"
    content: bytes
