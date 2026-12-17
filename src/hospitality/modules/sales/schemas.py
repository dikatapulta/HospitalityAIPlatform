"""Схемы границ запроса (spec 0098 §3–§5): кто действует, запрос, строки, отметки, оплаты.

`SalesActor` — личность, отметка и действующие замещения (spec 0108 §4): полномочие
спрашивают у него (`can`), а не у отметки, — иначе заместитель не действовал бы «за» другого.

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
from hospitality.platform.models import StaffRole
from hospitality.platform.sales_access import SalesAccess, SalesDepartment, SalesPermission
from hospitality.platform.staff_actions import StaffActor

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

MAX_INQUIRY_LINES: Final = 50
MAX_ROOMS: Final = 2000

Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
_Text500 = Annotated[str, Field(min_length=1, max_length=500)]


class DeputyGrant(BaseModel):
    """Действующее замещение: за кого, в каком отделе и какими полномочиями (spec 0108 §4)."""

    model_config = ConfigDict(frozen=True)

    absent_user_id: uuid.UUID
    department: SalesDepartment
    permissions: frozenset[SalesPermission]


class SalesActor(BaseModel):
    """Кто действует: личность из кабинета, его отметка доступа и замещения на момент действия.

    `hotel_manager` — уровень «Менеджер отеля»: назначает замещения без отметки раздела.
    `deputy_for` заполняет `substitution.load_sales_actor`; без него заместитель действует
    только своими полномочиями — отказ, а не лишнее право.
    """

    model_config = ConfigDict(frozen=True)

    staff: StaffActor
    access: SalesAccess
    hotel_manager: bool = False
    deputy_for: tuple[DeputyGrant, ...] = ()

    @classmethod
    def from_staff(cls, staff: StaffContext) -> SalesActor:
        return cls(
            staff=staff.actor(),
            access=staff.sales_access,
            hotel_manager=staff.role_key is StaffRole.MANAGER,
        )

    @property
    def user_id(self) -> uuid.UUID:
        return self.staff.user_id

    def can(self, permission: SalesPermission, department: SalesDepartment) -> bool:
        """Полномочие в отделе — своё или замещаемого."""
        return (
            self.access.has(permission, department)
            or self.on_behalf_of(permission, department) is not None
        )

    def on_behalf_of(
        self, permission: SalesPermission, department: SalesDepartment
    ) -> uuid.UUID | None:
        """За кого действует: None — своим полномочием (или его нет вовсе)."""
        if self.access.has(permission, department):
            return None
        return next(
            (
                grant.absent_user_id
                for grant in self.deputy_for
                if grant.department is department and permission in grant.permissions
            ),
            None,
        )

    def can_view(self, department: SalesDepartment) -> bool:
        return self.access.can_view(department) or any(
            grant.department is department for grant in self.deputy_for
        )

    def can_edit(self, department: SalesDepartment) -> bool:
        return self.can(SalesPermission.WORK, department)

    @property
    def visible_departments(self) -> frozenset[SalesDepartment]:
        return frozenset(d for d in SalesDepartment if self.can_view(d))

    @property
    def works_anywhere(self) -> bool:
        """Ведёт хоть один отдел — клиенты общие, правит их любой ведущий."""
        return any(self.can_edit(d) for d in SalesDepartment)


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
    payer_client_id: uuid.UUID | None = None
    recipient_client_id: uuid.UUID | None = None
    check_in: date | None = None
    check_out: date | None = None
    rooms_count: int | None = Field(default=None, ge=1, le=MAX_ROOMS)
    guests_count: int | None = Field(default=None, ge=1, le=10_000)
    manager_user_id: uuid.UUID | None = None
    received_at: AwareDatetime | None = None
    linked_inquiry_id: uuid.UUID | None = None
    # Строка 3D-витрины — её создаёт подписчик витрины (#1513), не форма.
    showroom_request_id: uuid.UUID | None = None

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
    # None — «тот же, кто заказчик».
    payer_client_id: uuid.UUID | None = None
    recipient_client_id: uuid.UUID | None = None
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


class AvailabilityCheckRead(BaseModel):
    """«Проверил {кто}, {когда}» (§5)."""

    model_config = ConfigDict(from_attributes=True)

    checked_at: datetime
    checked_by_user_id: uuid.UUID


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
    payer_client_id: uuid.UUID | None
    recipient_client_id: uuid.UUID | None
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
    showroom_request_id: uuid.UUID | None
    confirmed_at: datetime | None
    closed_at: datetime | None
    created_at: datetime
    milestones: list[MilestoneRead] = []
    next_step: MilestoneKey | None = None
    # «Брони до {n} номеров ведёт отдел бронирования» — кнопки «Передать» и «Оставить» (§4).
    transfer_suggested: bool = False
    # Сотрудник ведёт запрос: полномочие `work` в его отделе (своё или замещаемого).
    editable: bool = False
    # «Проверено в PMS» на нынешний расчёт; `availability_stale` — отметка была, но даты или
    # номера с тех пор изменились: «проверьте наличие заново» (§5).
    availability_check: AvailabilityCheckRead | None = None
    availability_stale: bool = False

    @property
    def label(self) -> str:
        return f"П-{self.number}"

    @property
    def payer_id(self) -> uuid.UUID | None:
        """Кому счёт: плательщик, не назван — заказчик (§3)."""
        return self.payer_client_id or self.client_id

    @property
    def recipient_id(self) -> uuid.UUID | None:
        """Кто живёт или празднует: получатель услуг, не назван — заказчик (§3)."""
        return self.recipient_client_id or self.client_id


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
