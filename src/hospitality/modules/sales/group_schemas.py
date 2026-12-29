"""Схемы границ группы (spec 0098 §6): сроки, версии списка гостей и «Что изменилось», отметки
загрузки в PMS по строкам, лист для служб и «Принято».

Строки списка несут имена гостей — ПД (PII_REGISTRY): в логи идут только id и счётчики.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from hospitality.modules.sales.group_models import PmsRowStatus
from hospitality.modules.sales.pms_schemas import PmsReportState
from hospitality.platform.sales_access import SalesDepartment

MAX_ROOMING_ROWS: Final = 1000
_LOCAL_TIME: Final = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class DeadlineKey(enum.StrEnum):
    """Срок группы (§6): каждый порождает задачу менеджеру (`task_group_rules.py`)."""

    HOLD = "hold"
    PREPAYMENT = "prepayment"
    FINAL_LIST = "final_list"
    FREE_REDUCTION = "free_reduction"


DEADLINE_LABELS: Final[dict[DeadlineKey, str]] = {
    DeadlineKey.HOLD: "Придержка до",
    DeadlineKey.PREPAYMENT: "Предоплата до",
    DeadlineKey.FINAL_LIST: "Список гостей до",
    DeadlineKey.FREE_REDUCTION: "Бесплатное уменьшение до",
}


class GroupDeadline(BaseModel):
    """Срок: `manual` — поставлен рукой; иначе посчитан по правилу отеля от заезда или не задан."""

    key: DeadlineKey
    due: date | None
    manual: bool


class GroupDeadlinesWrite(BaseModel):
    """Сроки рукой; пусто — срок снова по правилу отеля. Срок в прошлом — ERR-SALES-007."""

    model_config = ConfigDict(extra="forbid")

    hold: date | None = None
    prepayment: date | None = None
    final_list: date | None = None
    free_reduction: date | None = None


class GroupDeadlineDue(BaseModel):
    """Срок открытой группы — для задачи менеджеру и «Что может сорваться» обзора."""

    inquiry_id: uuid.UUID
    number: int
    department: SalesDepartment
    manager_user_id: uuid.UUID | None
    key: DeadlineKey
    due: date


class RoomingRemarkCode(enum.StrEnum):
    """Замечание проверки списка (§6): называет, а загрузку не блокирует."""

    EMPTY_LAST_NAME = "empty_last_name"
    BAD_DATE = "bad_date"
    DATES_OUTSIDE = "dates_outside"
    DUPLICATE = "duplicate"
    TOO_MANY_ROOMS = "too_many_rooms"


class RoomingRemark(BaseModel):
    """Замечание: строка файла (`line`) или список целиком (None)."""

    model_config = ConfigDict(frozen=True)

    code: RoomingRemarkCode
    line: int | None = None


class RoomingRowRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line: int
    last_name: str
    first_name: str | None
    room_type: str | None
    check_in: date | None
    check_out: date | None
    roommate: str | None
    note: str | None
    pms_status: PmsRowStatus | None
    pms_reason: str | None


class RoomingVersionRead(BaseModel):
    """Версия списка; `created` — False, когда тот же список уже был последней версией."""

    id: uuid.UUID
    inquiry_id: uuid.UUID
    version: int
    rows_count: int
    rooms_count: int
    remarks: list[RoomingRemark]
    created_at: datetime
    created_by_user_id: uuid.UUID
    rows: list[RoomingRowRead]
    created: bool = True


class RoomingChange(BaseModel):
    """Строка «Что изменилось»: добавлен, убран, заменён (кто вместо кого — те же тип и даты),
    сменил даты или тип номера."""

    kind: Literal["added", "removed", "replaced", "changed"]
    before: RoomingRowRead | None
    after: RoomingRowRead | None


class RoomingDiff(BaseModel):
    version: int
    against: int | None
    added: int
    removed: int
    replaced: int
    changed: int
    items: list[RoomingChange]


class PmsMark(BaseModel):
    """Результат загрузки в PMS по строкам последней версии; `status` None — снять отметку.
    «PMS не приняла» — с причиной."""

    model_config = ConfigDict(extra="forbid")

    row_ids: list[uuid.UUID] = Field(min_length=1, max_length=MAX_ROOMING_ROWS)
    status: PmsRowStatus | None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None

    @model_validator(mode="after")
    def _reason_for_rejected(self) -> Self:
        if self.status is PmsRowStatus.REJECTED and not self.reason:
            raise ValueError("reason is required when PMS rejected the row")
        if self.status is not PmsRowStatus.REJECTED:
            self.reason = None
        return self


class SheetRooms(BaseModel):
    model_config = ConfigDict(frozen=True)

    room_type: str
    rooms: int


class SheetInput(BaseModel):
    """Что менеджер пишет в лист сам; даты, гостей, номера и менеджера лист берёт из запроса,
    расчёта и последней версии списка гостей."""

    model_config = ConfigDict(extra="forbid")

    arrival_time: Annotated[str, Field(pattern=_LOCAL_TIME)] | None = None
    early_check_in: Annotated[_Text, Field(max_length=200)] | None = None
    late_check_out: Annotated[_Text, Field(max_length=200)] | None = None
    meals: Annotated[_Text, Field(max_length=500)] | None = None
    wishes: Annotated[_Text, Field(max_length=1000)] | None = None


class SheetAckRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    service_key: str
    user_id: uuid.UUID
    acked_at: datetime


class SheetRead(BaseModel):
    id: uuid.UUID
    inquiry_id: uuid.UUID
    number: int
    version: int
    arrival_date: date
    arrival_time: str | None
    departure_date: date
    guests: int
    rooms: list[SheetRooms]
    early_check_in: str | None
    late_check_out: str | None
    meals: str | None
    wishes: str | None
    manager_user_id: uuid.UUID | None
    services: list[str]
    rooming_version_id: uuid.UUID | None
    changes: list[str]
    sent_at: datetime
    sent_by_user_id: uuid.UUID
    acks: list[SheetAckRead]
    # False — «Отправить службам» без изменений вернул прежнюю версию: пуша нет.
    created: bool = True

    @property
    def pending_services(self) -> list[str]:
        acked = {ack.service_key for ack in self.acks}
        return [key for key in self.services if key not in acked]


class SheetDraft(BaseModel):
    """Что уйдёт в следующую версию листа, кроме текста менеджера, — для формы карточки."""

    arrival_date: date | None
    departure_date: date | None
    guests: int | None
    rooms: list[SheetRooms]
    manager_user_id: uuid.UUID | None
    services: list[str]
    rooming_version: int | None
    last: SheetRead | None


class GroupRead(BaseModel):
    """Раздел «Группа» карточки запроса: сроки, последняя версия списка и её сравнение
    с предыдущей, номера версий, лист."""

    inquiry_id: uuid.UUID
    deadlines: list[GroupDeadline]
    rooming: RoomingVersionRead | None
    rooming_versions: list[int]
    diff: RoomingDiff | None
    sheet: SheetDraft


class ServiceSheet(BaseModel):
    """Строка страницы «Листы для служб»: последняя версия листа и службы сотрудника среди
    получателей. Гостей поимённо видит только ресепшен (`guests_list`), остальные — числа."""

    sheet: SheetRead
    my_services: list[str]
    guests_list: list[RoomingRowRead] | None


class SheetAwaitingAck(BaseModel):
    """Лист без «Принято» за `sheet_ack_hours` до заезда — для задачи менеджеру
    (`task_group_rules.py`). `arrival_at` — заезд по поясу отеля."""

    inquiry_id: uuid.UUID
    number: int
    department: SalesDepartment
    manager_user_id: uuid.UUID | None
    sheet_id: uuid.UUID
    version: int
    arrival_date: date
    arrival_at: datetime
    pending_services: list[str]


class NightCell(BaseModel):
    """Клетка «ночь × категория»: нужно по расчёту и свободно по PMS (None — «нет данных»: нет
    отчёта наличия по категориям, ночи в нём или кода у категории, spec 0100 §2). `short` —
    свободных по отчёту меньше, чем ещё нужно сверх номеров своего блока."""

    room_type: str
    needed: int
    pms_free: int | None = None
    short: bool = False


class NightRow(BaseModel):
    night: date
    cells: list[NightCell]
    needed: int


class NightTable(BaseModel):
    """Наличие (spec 0098 §5): ночи расчёта по категориям. `hotel_free_min` — «по всему отелю
    свободно не меньше {n}» за ночи группы из отчёта без категорий; None — отчёт их не покрывает.
    `by_type` — отчёт по категориям, из которого `pms_free`; None — отчёта нет.
    Это не подтверждение: подтверждает «Проверено в PMS»."""

    categories: list[str]
    rows: list[NightRow]
    hotel_free_min: int | None
    hotel_taken_at: datetime | None
    by_type: PmsReportState | None = None
