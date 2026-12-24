"""Схемы обзора отдела за месяц (spec 0098 §8, #1514): четыре вопроса руководителя, четыре
показателя денег, разбивки и «Не смогли продать». Ключи — значения перечислений и списков
отеля; надписи к ним ставит кабинет."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from hospitality.modules.sales.models import InquiryKind, InquirySource, InquiryStatus
from hospitality.platform.sales_access import SalesDepartment


class Bucket(BaseModel):
    """Строка разбивки: ключ (статус, источник, сегмент, причина, правило; None — не указан),
    сколько, сколько дошли до «Подтверждено» и сумма."""

    model_config = ConfigDict(frozen=True)

    key: str | None
    count: int
    reached: int = 0
    amount: Decimal = Decimal(0)


class StaffRow(BaseModel):
    """Показатели сотрудника за месяц — данные работника: только руководителю (spec 0108 §5)."""

    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    received: int
    reached: int
    confirmed: Decimal
    plan: Decimal | None
    # Среднее время первого ответа в рабочих секундах; ответов не было — None.
    first_reply_seconds: int | None


class LostSale(BaseModel):
    """«Не смогли продать»: отказ «Нет номеров на даты» или «Зал занят» и сумма расчёта."""

    model_config = ConfigDict(frozen=True)

    inquiry_id: uuid.UUID
    number: int
    reason: str
    amount: Decimal | None


class OverviewInquiry(BaseModel):
    """Строка списка запросов месяца для файла: без клиента и описания (там бывают имена)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    number: int
    received_at: datetime
    off_hours: bool
    source: InquirySource
    kind: InquiryKind
    status: InquiryStatus
    manager_user_id: uuid.UUID | None
    rooms_count: int | None
    check_in: date | None
    check_out: date | None
    amount: Decimal | None


class Overview(BaseModel):
    """Обзор отдела за месяц. «Оказано» — None: «Итога группы» при закрытии расчёта ещё нет."""

    model_config = ConfigDict(frozen=True)

    department: SalesDepartment
    month: date
    # Вопрос 1 — что в работе: открытые запросы по статусам.
    open_by_status: list[Bucket]
    # Вопрос 2 — кому не ответили.
    unassigned: int
    over_norm: int
    # Вопрос 3 — деньги: вехи месяца к получению и задолженность.
    expected: Decimal
    expected_count: int
    overdue: Decimal
    overdue_count: int
    # Вопрос 4 — что может сорваться: просроченные дела отдела по правилам и сроки групп
    # на `RISK_DAYS` вперёд по видам (ключ — правило задачи срока).
    overdue_tasks: list[Bucket]
    group_deadlines: list[Bucket]
    # Четыре показателя денег.
    in_work: Decimal
    confirmed: Decimal
    delivered: Decimal | None
    received: Decimal
    plan: Decimal | None
    # Запросы месяца.
    received_inquiries: int
    off_hours: int
    sources: list[Bucket]
    segments: list[Bucket]
    lost_reasons: list[Bucket]
    cannot_sell: list[LostSale]
    # None — сотрудник не руководитель отдела: показатели сотрудников ему не показываются.
    staff: list[StaffRow] | None
    inquiries: list[OverviewInquiry]


class MarketReportRead(BaseModel):
    """Блок «Отель и рынок» (spec 0100 §8): снимок отчёта о рынке за период. Загрузка —
    в процентах, цена ночи и доход на номер — в валюте отчёта, индексы — отель к рынку × 100;
    `backend` `fake` — учебный режим."""

    model_config = ConfigDict(frozen=True, from_attributes=True)

    period_start: date
    period_end: date
    currency: str
    hotel_occupancy: Decimal
    hotel_adr: Decimal
    hotel_revpar: Decimal
    market_occupancy: Decimal
    market_adr: Decimal
    market_revpar: Decimal
    occupancy_index: Decimal
    adr_index: Decimal
    revpar_index: Decimal
    backend: str
    uploaded_at: datetime
