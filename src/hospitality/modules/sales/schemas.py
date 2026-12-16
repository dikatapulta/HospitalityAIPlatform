"""Схемы границ запроса (spec 0098 §3–§5): кто действует, запрос, строки, отметки, оплаты.

Сумма — `Decimal` с двумя знаками, не float: расчёт уходит клиенту и сверяется с 1С.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Final, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.sales.models import (
    InquiryKind,
    InquirySource,
    InquiryStatus,
    PaymentKind,
)
from hospitality.modules.sales.steps import (
    KINDS_BY_DEPARTMENT,
    MILESTONE_LABELS,
    VALUE_REQUIRED,
    MilestoneKey,
)
from hospitality.platform.sales_access import SalesAccess, SalesDepartment
from hospitality.platform.staff_actions import StaffActor

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

MAX_INQUIRY_LINES: Final = 50
MAX_ROOMS: Final = 2000

Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
_Text500 = Annotated[str, Field(min_length=1, max_length=500)]


class SalesActor(BaseModel):
    """Кто действует: личность из кабинета и его отметка доступа на момент действия."""

    model_config = ConfigDict(frozen=True)

    staff: StaffActor
    access: SalesAccess

    @classmethod
    def from_staff(cls, staff: StaffContext) -> SalesActor:
        return cls(staff=staff.actor(), access=staff.sales_access)

    @property
    def user_id(self) -> uuid.UUID:
        return self.staff.user_id


def _check_dates(check_in: date | None, check_out: date | None) -> None:
    if (check_in is None) != (check_out is None):
        raise ValueError("check_in and check_out go together")
    if check_in is not None and check_out is not None and check_out <= check_in:
        raise ValueError("check_out must be after check_in")


class InquiryCreate(BaseModel):
    """Новый запрос. Вид отдела номеров выводится из числа номеров по порогу группы (§4):
    `kind` нужен для условий на период и когда номеров ещё не назвали."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    department: SalesDepartment
    kind: InquiryKind | None = None
    source: InquirySource
    summary: _Text500
    client_id: uuid.UUID | None = None
    contact_id: uuid.UUID | None = None
    check_in: date | None = None
    check_out: date | None = None
    rooms_count: int | None = Field(default=None, ge=1, le=MAX_ROOMS)
    guests_count: int | None = Field(default=None, ge=1, le=10_000)
    manager_user_id: uuid.UUID | None = None
    received_at: AwareDatetime | None = None
    linked_inquiry_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _check_dates(self.check_in, self.check_out)
        if self.contact_id is not None and self.client_id is None:
            raise ValueError("contact_id needs client_id")
        if self.kind is not None and self.kind not in KINDS_BY_DEPARTMENT[self.department]:
            raise ValueError(f"{self.department.value} department does not handle {self.kind}")
        return self


class InquiryUpdate(BaseModel):
    """Правка шапки запроса: применяются только переданные поля (None — очистить)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: InquirySource | None = None
    summary: _Text500 | None = None
    client_id: uuid.UUID | None = None
    contact_id: uuid.UUID | None = None
    check_in: date | None = None
    check_out: date | None = None
    rooms_count: int | None = Field(default=None, ge=1, le=MAX_ROOMS)
    guests_count: int | None = Field(default=None, ge=1, le=10_000)

    @model_validator(mode="after")
    def _dates_together(self) -> Self:
        if ("check_in" in self.model_fields_set) != ("check_out" in self.model_fields_set):
            raise ValueError("check_in and check_out are changed together")
        _check_dates(self.check_in, self.check_out)
        if "summary" in self.model_fields_set and self.summary is None:
            raise ValueError("summary cannot be cleared")
        if "source" in self.model_fields_set and self.source is None:
            raise ValueError("source cannot be cleared")
        return self


class StatusChange(BaseModel):
    """Смена статуса; причина — ключ `TenantConfig.sales.lost_reasons`, ровно у отказа."""

    model_config = ConfigDict(extra="forbid")

    status: InquiryStatus
    lost_reason: str | None = Field(default=None, max_length=32)

    @model_validator(mode="after")
    def _reason_only_for_lost(self) -> Self:
        if (self.status is InquiryStatus.LOST) != (self.lost_reason is not None):
            raise ValueError("lost_reason is required for lost and only for lost")
        return self


class MilestoneMark(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    key: MilestoneKey
    value: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def _value_when_required(self) -> Self:
        if self.key in VALUE_REQUIRED and self.value is None:
            raise ValueError(f"{self.key.value} needs a value (block code or number)")
        return self


class MilestoneRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: MilestoneKey
    value: str | None
    marked_at: datetime
    marked_by_user_id: uuid.UUID | None

    @property
    def label(self) -> str:
        return MILESTONE_LABELS[self.key]


class InquiryRead(BaseModel):
    """Запрос глазами сотрудника: шапка, отметки, следующий шаг, подсказка передачи."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    number: int
    department: SalesDepartment
    kind: InquiryKind
    source: InquirySource
    status: InquiryStatus
    client_id: uuid.UUID | None
    contact_id: uuid.UUID | None
    summary: str
    check_in: date | None
    check_out: date | None
    rooms_count: int | None
    guests_count: int | None
    manager_user_id: uuid.UUID | None
    received_at: datetime
    first_reply_at: datetime | None
    lost_reason: str | None
    linked_inquiry_id: uuid.UUID | None
    same_group_id: uuid.UUID | None
    kept_in_sales: bool
    booking_request_id: uuid.UUID | None
    confirmed_at: datetime | None
    closed_at: datetime | None
    created_at: datetime
    milestones: list[MilestoneRead] = []
    next_step: MilestoneKey | None = None
    # «Брони до {n} номеров ведёт отдел бронирования» — кнопки «Передать» и «Оставить» (§4).
    transfer_suggested: bool = False
    # Сотрудник правит запрос: свой отдел и не «смотрит»; связанный чужой — только чтение.
    editable: bool = False

    @property
    def label(self) -> str:
        return f"П-{self.number}"


class InquiryLineInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    room_type: str = Field(min_length=1, max_length=63)
    rooms: int = Field(ge=1, le=MAX_ROOMS)
    comp_rooms: int = Field(default=0, ge=0, le=MAX_ROOMS)
    check_in: date
    check_out: date
    # Тариф за ночь; None — цена ещё не названа.
    rate: Money | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        _check_dates(self.check_in, self.check_out)
        if self.comp_rooms > self.rooms:
            raise ValueError("comp_rooms cannot exceed rooms")
        return self


class InquiryLineRead(InquiryLineInput):
    model_config = ConfigDict(from_attributes=True, extra="ignore")

    position: int

    @property
    def nights(self) -> int:
        return (self.check_out - self.check_in).days

    @property
    def amount(self) -> Decimal | None:
        """(номеров − бесплатных) × ночей × тариф (§5); без тарифа — None."""
        if self.rate is None:
            return None
        return (self.rooms - self.comp_rooms) * self.nights * self.rate


class MonthAmount(BaseModel):
    month: date  # первое число месяца, в котором ночь
    amount: Decimal


class InquiryTotal(BaseModel):
    """Сумма расчёта: по строкам с тарифом; `complete` — тариф есть у всех строк."""

    total: Decimal
    complete: bool
    by_month: list[MonthAmount]
    lines: list[InquiryLineRead]


class PaymentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: PaymentKind
    amount: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]
    due_date: date


class PaymentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    inquiry_id: uuid.UUID
    kind: PaymentKind
    amount: Decimal
    due_date: date
    paid_at: datetime | None
    paid_by_user_id: uuid.UUID | None
    basis: str | None
    created_at: datetime
