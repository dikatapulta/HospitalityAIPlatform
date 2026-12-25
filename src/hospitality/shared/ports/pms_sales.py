"""Отчёты Opera для раздела «Продажи»: наличие по категориям, блоки групп и выручка по
источникам (spec 0100 §2).

Типы порта `PmsPort` (`shared/ports/pms.py`): методы `fetch_availability_by_type`,
`fetch_blocks` и `fetch_production` отдают их, адаптеры — `integrations/pms/`. Свой файл,
а не строки в `pms.py`: у порта пять читателей, а эти типы читает только модуль `sales`.

Имён, броней и гостей нет ни в одном: наличие — ночь, категория номера (код Opera)
и сколько свободно для продажи; блок — код, даты, состояние, срок снятия и числа
по категориям (ADR-004); выручка — месяц, сегмент, источник и компания или агентство, частные
лица — без имени, одной строкой. Чего отчёт Opera не отдаёт, того в снимке нет: `None`.

Снимки проверяют себя при создании, как снимок проживаний: адаптер не может отдать ядру
ночь дважды, дыру в ночах или категорию, которой у какой-то ночи нет, — «нет строки» не значит
«мест нет»; блок с выездом раньше заезда, блок дважды, категорию блока дважды; строку выручки
дважды или месяц не с первого числа.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import groupby, pairwise
from typing import Final

# Код категории и код блока у Opera — до 20 символов; состояние блока — код из справочника.
MAX_ROOM_TYPE_LENGTH: Final = 20
MAX_BLOCK_CODE_LENGTH: Final = 20
MAX_BLOCK_STATUS_LENGTH: Final = 20
# Коды сегмента и источника — тоже до 20; компания или агентство — название из профиля Opera.
MAX_PRODUCTION_CODE_LENGTH: Final = 20
MAX_COMPANY_LENGTH: Final = 100


def _check_code(value: str, limit: int, name: str) -> None:
    if not value.strip() or value != value.strip() or len(value) > limit:
        raise ValueError(f"{name} must be 1..{limit} characters without outer spaces")


def _check_utc(moment: datetime) -> None:
    if moment.utcoffset() != timedelta(0):
        raise ValueError("taken_at must be an aware UTC datetime")


@dataclass(frozen=True)
class PmsRoomTypeNight:
    """Ночь с `night` на следующий день по календарю отеля: свободно для продажи по категории.

    `free_rooms` ≤ 0 — мест нет (у Opera с овербукингом число бывает отрицательным).
    """

    night: date
    room_type: str
    free_rooms: int

    def __post_init__(self) -> None:
        _check_code(self.room_type, MAX_ROOM_TYPE_LENGTH, "room_type")


@dataclass(frozen=True)
class PmsTypeAvailability:
    """Наличие по категориям, принятое в `taken_at` (UTC).

    Строки — по возрастанию (ночь, категория); ночи подряд, у каждой ночи — те же категории.
    """

    taken_at: datetime
    rows: tuple[PmsRoomTypeNight, ...]

    def __post_init__(self) -> None:
        _check_utc(self.taken_at)
        keys = [(row.night, row.room_type) for row in self.rows]
        if any(current <= previous for previous, current in pairwise(keys)):
            raise ValueError("rows must be ascending by night and room_type, without repeats")
        by_night = [
            (night, tuple(row.room_type for row in rows))
            for night, rows in groupby(self.rows, key=lambda row: row.night)
        ]
        for (previous, types_before), (current, types_now) in pairwise(by_night):
            if current - previous != timedelta(days=1):
                raise ValueError("nights must be consecutive")
            if types_now != types_before:
                raise ValueError("every night must list the same room types")

    @property
    def room_types(self) -> tuple[str, ...]:
        """Категории отчёта — у каждой ночи одни и те же."""
        if not self.rows:
            return ()
        first = self.rows[0].night
        return tuple(row.room_type for row in self.rows if row.night == first)


@dataclass(frozen=True)
class PmsBlockRoomType:
    """Категория блока: номеров в блоке, подобрано (забронировано гостями), заехало, отменено.

    `arrived` и `cancelled` — `None`, если отчёт этих колонок не отдаёт. Подобрано больше,
    чем в блоке, бывает (дозаказ сверх блока) — это расхождение для человека, а не ошибка файла.
    """

    room_type: str
    rooms: int
    picked_up: int
    arrived: int | None = None
    cancelled: int | None = None

    def __post_init__(self) -> None:
        _check_code(self.room_type, MAX_ROOM_TYPE_LENGTH, "room_type")
        counts = (self.rooms, self.picked_up, self.arrived, self.cancelled)
        if any(count is not None and count < 0 for count in counts):
            raise ValueError("block counts must not be negative")


@dataclass(frozen=True)
class PmsBlock:
    """Блок группы в Opera: код, даты заезда и выезда, состояние, срок снятия, категории.

    `status` — код состояния из справочника Opera отеля (что он значит, решает читатель);
    `cutoff` — срок снятия: после него неподобранные номера уходят в продажу; `None` — не задан.
    """

    block_code: str
    arrival: date
    departure: date
    status: str
    cutoff: date | None
    room_types: tuple[PmsBlockRoomType, ...]

    def __post_init__(self) -> None:
        _check_code(self.block_code, MAX_BLOCK_CODE_LENGTH, "block_code")
        _check_code(self.status, MAX_BLOCK_STATUS_LENGTH, "status")
        if self.departure < self.arrival:
            raise ValueError("departure is before arrival")
        types = [item.room_type for item in self.room_types]
        if not types or len(types) != len(set(types)):
            raise ValueError("a block needs room types, each once")


@dataclass(frozen=True)
class PmsBlockSnapshot:
    """Блоки на момент `taken_at` (UTC); `source_id` — у каждого принятого файла свой."""

    source_id: uuid.UUID
    taken_at: datetime
    blocks: tuple[PmsBlock, ...]

    def __post_init__(self) -> None:
        _check_utc(self.taken_at)
        codes = [block.block_code for block in self.blocks]
        if len(codes) != len(set(codes)):
            raise ValueError("block_code repeats within one snapshot")


@dataclass(frozen=True)
class PmsProductionRow:
    """Ночи и выручка номеров за месяц по сегменту, источнику и компании или агентству.

    `month` — первое число месяца; `segment` и `source` — коды справочников Opera отеля (что они
    значат, решает читатель); `company` — `None` у частных лиц: имён в отчёте нет (ADR-004).
    `revenue` — в валюте отеля, бывает отрицательной (сторно).
    """

    month: date
    segment: str
    source: str
    company: str | None
    room_nights: int
    revenue: Decimal

    def __post_init__(self) -> None:
        if self.month.day != 1:
            raise ValueError("month must be the first day of a month")
        _check_code(self.segment, MAX_PRODUCTION_CODE_LENGTH, "segment")
        _check_code(self.source, MAX_PRODUCTION_CODE_LENGTH, "source")
        if self.company is not None:
            _check_code(self.company, MAX_COMPANY_LENGTH, "company")
        if self.room_nights < 0:
            raise ValueError("room_nights must not be negative")
        if not self.revenue.is_finite():
            raise ValueError("revenue must be a finite amount")


@dataclass(frozen=True)
class PmsProduction:
    """Выручка по источникам, принятая в `taken_at` (UTC): строки всех месяцев файла.

    Месяца в файле нет — о нём ничего не известно, это не «ноль ночей» (`months`).
    """

    taken_at: datetime
    rows: tuple[PmsProductionRow, ...]

    def __post_init__(self) -> None:
        _check_utc(self.taken_at)
        keys = [(row.month, row.segment, row.source, row.company) for row in self.rows]
        if len(keys) != len(set(keys)):
            raise ValueError("month, segment, source and company repeat within one snapshot")

    @property
    def months(self) -> frozenset[date]:
        return frozenset(row.month for row in self.rows)
