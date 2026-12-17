"""Схемы «Передать дела» и журнала выгрузок (spec 0108 §3–§4)."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.sales.models import InquiryKind, InquiryStatus
from hospitality.modules.sales.work_schemas import MAX_HANDOVER_NOTE
from hospitality.platform.sales_access import SalesDepartment, SalesPermission

# «Выгрузки сотрудника за 30 дней» в «Передать дела» (spec 0108 §4).
EXPORTS_LOOKBACK_DAYS: Final = 30


class ExportKind(enum.StrEnum):
    """Что выгружено файлом (spec 0108 §3) — значение строки журнала изменений."""

    GUESTS = "guests"
    CLIENTS = "clients"
    ATTACHMENT = "attachment"
    FINANCE = "finance"


# Персональные данные — `export_pd`, деньги отдела — `finance`.
EXPORT_PERMISSIONS: Final[dict[ExportKind, SalesPermission]] = {
    ExportKind.GUESTS: SalesPermission.EXPORT_PD,
    ExportKind.CLIENTS: SalesPermission.EXPORT_PD,
    ExportKind.ATTACHMENT: SalesPermission.EXPORT_PD,
    ExportKind.FINANCE: SalesPermission.FINANCE,
}


class ExportRead(BaseModel):
    """Строка «Выгрузки сотрудника»: что, когда и сколько строк — без содержимого."""

    kind: ExportKind
    occurred_at: datetime
    rows_count: int | None


class HandoverInquiry(BaseModel):
    """Открытый запрос уходящего — строка списка «Передать дела»: без сути и сумм."""

    id: uuid.UUID
    number: int
    department: SalesDepartment
    kind: InquiryKind
    status: InquiryStatus

    @property
    def label(self) -> str:
        return f"П-{self.number}"


class HandoverPreview(BaseModel):
    """Что держит сотрудник: открытые запросы отделов, которые действующий вправе передать,
    клиенты, где он ответственный, и его выгрузки за 30 дней — отозвать их нельзя, но видно,
    что ушло."""

    user_id: uuid.UUID
    inquiries: list[HandoverInquiry]
    client_ids: list[uuid.UUID]
    exports: list[ExportRead]


class HandoverItem(BaseModel):
    """Отдельный преемник запроса; `to_user_id` None — в «Без ответственного»."""

    model_config = ConfigDict(frozen=True)

    inquiry_id: uuid.UUID
    to_user_id: uuid.UUID | None


class HandoverPlan(BaseModel):
    """«Передать дела»: всё — одному преемнику (`successor_user_id`) или по списку (`items`
    перекрывает преемника). Запрос без преемника уходит в «Без ответственного»; клиенты — тому
    же преемнику, без него — без ответственного. Записка — каждой строке передачи."""

    model_config = ConfigDict(frozen=True)

    successor_user_id: uuid.UUID | None = None
    items: tuple[HandoverItem, ...] = ()
    note: str | None = Field(default=None, max_length=MAX_HANDOVER_NOTE)


class HandoverDone(BaseModel):
    """Итог «Передать дела»: сколько запросов передано, сколько ушло в «Без ответственного»,
    сколько клиентов сменили ответственного."""

    transferred: int
    unassigned: int
    clients: int
