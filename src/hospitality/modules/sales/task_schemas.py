"""Схемы границ дел и планов (spec 0098 §8, #1514): новая задача, задача глазами сотрудника,
«Мои дела», план менеджера."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.sales.task_models import TaskRule
from hospitality.platform.sales_access import SalesDepartment

# Надпись задачи правила — экран и пуш (без имён и сумм: пуш видно на заблокированном экране).
RULE_LABELS: Final[dict[TaskRule, str]] = {
    TaskRule.FIRST_REPLY: "Ответить клиенту",
    TaskRule.UNASSIGNED: "Назначить ответственного — ждёт дольше нормы",
    TaskRule.CLIENT_SILENT: "Клиент молчит после предложения",
    TaskRule.QUOTE_EXPIRED: "Срок предложения истёк",
    TaskRule.AGREEMENT_ENDING: "Договор клиента кончается",
    TaskRule.CLOSE_SETTLEMENT: "Закрыть расчёт",
    TaskRule.RECEIPT: "Поступление — отнести к вехе",
}
CLOSED_INQUIRY_RECEIPT: Final = "Оплата по закрытому запросу"
MANUAL_LABEL: Final = "Дело"

Amount = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]


class TaskCreate(BaseModel):
    """«Поставить задачу»: текст, день и время (без времени — к концу рабочего дня),
    исполнитель (не назван — сам), запрос или клиент."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=500)
    due_on: date
    due_time: time | None = None
    assignee_user_id: uuid.UUID | None = None
    inquiry_id: uuid.UUID | None = None
    client_id: uuid.UUID | None = None
    # Без запроса — отдел задачи; не назван — первый, который сотрудник ведёт.
    department: SalesDepartment | None = None

    @model_validator(mode="after")
    def _one_subject(self) -> Self:
        if self.inquiry_id is not None and self.client_id is not None:
            raise ValueError("a task belongs to an inquiry or a client, not both")
        return self


class TaskRead(BaseModel):
    """Задача глазами сотрудника. `behalf_of` — за кого (дело замещаемого); `for_heads` —
    задача руководителю отдела без исполнителя."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    rule: TaskRule
    label: str
    department: SalesDepartment | None
    inquiry_id: uuid.UUID | None
    inquiry_number: int | None
    client_id: uuid.UUID | None
    assignee_user_id: uuid.UUID | None
    due_at: datetime
    done_at: datetime | None
    overdue: bool
    behalf_of: uuid.UUID | None = None
    # Сотрудник может закрыть: исполнитель, его заместитель, руководитель отдела.
    closable: bool = False

    @property
    def for_heads(self) -> bool:
        return self.assignee_user_id is None

    @property
    def inquiry_label(self) -> str | None:
        return f"П-{self.inquiry_number}" if self.inquiry_number is not None else None


class MyTasks(BaseModel):
    """«Мои дела» (§8): просроченные и на сегодня, свои и замещаемого, руководителю —
    задачи отдела без исполнителя."""

    model_config = ConfigDict(frozen=True)

    overdue: list[TaskRead]
    today: list[TaskRead]


class TaskPush(BaseModel):
    """Кому позвать о сроке задачи: исполнитель и его заместители, у задачи руководителю —
    все с `assign` в отделе. Текст — надпись правила и номер запроса, без имён и сумм."""

    model_config = ConfigDict(frozen=True)

    task_id: uuid.UUID
    user_ids: frozenset[uuid.UUID]
    body: str


class TargetSet(BaseModel):
    """«План на месяц»: сумма менеджера в отделе; правка — новая строка (§8)."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    department: SalesDepartment
    month: date
    amount: Amount

    @model_validator(mode="after")
    def _first_day(self) -> Self:
        if self.month.day != 1:
            raise ValueError("month is the first day of the month")
        return self


class TargetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True, frozen=True)

    user_id: uuid.UUID
    department: SalesDepartment
    month: date
    amount: Decimal
    created_at: datetime
    created_by_user_id: uuid.UUID
