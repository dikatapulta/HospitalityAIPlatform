"""Схемы сверки с Opera для кабинета (spec 0100 §2): блок группы и выручка за месяц.

Имён гостей в них нет (ADR-004). Код блока и компания — данные отдела: в логи не идут.
"""

from __future__ import annotations

import enum
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict


class PmsReportState(BaseModel):
    """Когда принят отчёт; `stale` — старше порога молчания; `training` — Fake-адаптер."""

    model_config = ConfigDict(frozen=True)

    taken_at: datetime
    stale: bool
    training: bool


class BlockDifferenceKind(enum.StrEnum):
    """Чем блок Opera расходится с запросом; решает человек."""

    MISSING = "missing"  # блока с этим кодом в отчёте нет
    STATUS = "status"  # состояние блока номера не держит
    DATES = "dates"
    ROOMS = "rooms"
    CUTOFF = "cutoff"  # срок снятия раньше срока придержки в запросе


class BlockDifference(BaseModel):
    """Расхождение «в Opera / в запросе»: `rooms` — числа номеров (`room_type` None — общее),
    `dates` — заезд и выезд, `cutoff` — срок снятия и срок придержки запроса."""

    model_config = ConfigDict(frozen=True)

    kind: BlockDifferenceKind
    room_type: str | None = None
    pms_rooms: int | None = None
    plan_rooms: int | None = None
    pms_dates: tuple[date, ...] = ()
    plan_dates: tuple[date, ...] = ()


class BlockTypeRow(BaseModel):
    """Категория блока: числа Opera; `arrived` и `cancelled` — None, если отчёт их не отдаёт."""

    model_config = ConfigDict(frozen=True)

    room_type: str
    rooms: int
    picked_up: int
    arrived: int | None
    cancelled: int | None


class BlockRead(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: str
    status: str
    arrival: date
    departure: date
    cutoff: date | None
    rooms: int
    picked_up: int
    room_types: list[BlockTypeRow]


class BlockCheck(BaseModel):
    """Сверка блока группы. `code` — из отметки «Придержка в Opera»; отметки нет — `candidates`:
    блоки Opera на те же даты, из которых менеджер узнаёт свой. `unmatched` — категории расчёта
    без кода Opera: из-за них сверено только общее число номеров. `rooms_compared` — False, когда
    в запросе нет дат или числа номеров: сверять не с чем."""

    model_config = ConfigDict(frozen=True)

    report: PmsReportState
    code: str | None
    block: BlockRead | None
    differences: list[BlockDifference]
    candidates: list[BlockRead]
    unmatched: list[str]
    rooms_compared: bool


class ProductionLine(BaseModel):
    """Строка выручки: сегмент, источник (подпись отеля или код) или компания; None — частные
    лица и брони без компании."""

    model_config = ConfigDict(frozen=True)

    label: str | None
    room_nights: int
    revenue: Decimal


class ProductionRead(BaseModel):
    """Выручка номеров по Opera за месяц. `covered` — есть ли месяц в отчёте: нет — чисел нет,
    а не ноль. `plan_revenue` — сегменты, которые ведёт отдел (`plan_segments`); их в настройке
    нет — None: с планом не сверить. `month_over` — месяц закончился, выручка полная."""

    model_config = ConfigDict(frozen=True)

    report: PmsReportState
    month: date
    month_over: bool
    covered: bool
    room_nights: int
    revenue: Decimal
    segments: list[ProductionLine]
    sources: list[ProductionLine]
    companies: list[ProductionLine]
    plan_segments: list[str]
    plan_revenue: Decimal | None
