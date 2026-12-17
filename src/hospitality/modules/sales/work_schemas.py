"""Схемы границ ответственного, замещения и карточки связи (spec 0098 §4, spec 0108 §3–§4)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.sales.models import InquiryKind, InquiryStatus
from hospitality.modules.sales.schemas import InquiryRead
from hospitality.modules.sales.steps import MilestoneKey
from hospitality.platform.sales_access import SalesDepartment, SalesPermission

MAX_HANDOVER_NOTE: Final = 1000


class UnassignedRead(BaseModel):
    """Строка очереди «Без ответственного»: запрос и «ждёт {время}» от получения."""

    inquiry: InquiryRead
    waiting_seconds: int


class HandoverRead(BaseModel):
    """Строка ленты «Передан: {от кого} → {кому}»; `to_user_id` None — в «Без ответственного».
    `note` — «Что важно знать преемнику», видит только тот, кто ведёт отдел. `by_user_id` None —
    отпущен автоматически: доступ менеджера сняли без «Передать дела» (spec 0108 §4)."""

    id: uuid.UUID
    inquiry_id: uuid.UUID
    from_user_id: uuid.UUID | None
    to_user_id: uuid.UUID | None
    by_user_id: uuid.UUID | None
    on_behalf_of_user_id: uuid.UUID | None
    note: str | None
    created_at: datetime


class SubstitutionCreate(BaseModel):
    """«{кто} замещает {кого} с {дата} по {дата}» — дни отеля включительно (spec 0108 §4)."""

    model_config = ConfigDict(extra="forbid")

    absent_user_id: uuid.UUID
    deputy_user_id: uuid.UUID
    department: SalesDepartment
    starts_on: date
    ends_on: date
    permissions: frozenset[SalesPermission] = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.ends_on < self.starts_on:
            raise ValueError("ends_on must not be before starts_on")
        if self.absent_user_id == self.deputy_user_id:
            raise ValueError("a deputy is someone else")
        return self

    @property
    def days(self) -> int:
        return (self.ends_on - self.starts_on).days + 1


class SubstitutionRead(BaseModel):
    id: uuid.UUID
    absent_user_id: uuid.UUID
    deputy_user_id: uuid.UUID
    department: SalesDepartment
    starts_on: date
    ends_on: date
    permissions: frozenset[SalesPermission]
    created_by_user_id: uuid.UUID
    created_at: datetime
    ended_at: datetime | None


class LinkCard(BaseModel):
    """Карточка связи (spec 0108 §3): что видит отдел по связанному запросу другого отдела —
    без переписки, списка гостей, тарифов, сумм и вложений. `state_steps` — отмеченные шаги
    брони или зала (придержка, бронь, заезд; зал придержан и подтверждён, мероприятие прошло)."""

    id: uuid.UUID
    number: int
    department: SalesDepartment
    kind: InquiryKind
    status: InquiryStatus
    check_in: date | None
    check_out: date | None
    rooms_count: int | None
    guests_count: int | None
    manager_user_id: uuid.UUID | None
    state_steps: list[MilestoneKey]

    @property
    def label(self) -> str:
        return f"П-{self.number}"
