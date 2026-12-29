"""Порт отчёта о рынке (spec 0100 §8, P-3, ADR-007): числа отеля и рынка из файла отчёта.

Устроен по канону `shared/ports/file_storage.py`: `typing.Protocol`, исключение порта рядом,
адаптеры — `integrations/market_report/` (Fake обязателен), общий контрактный набор
`tests/test_market_report_port.py`, выбор адаптера — только composition root (`app.py`),
который кладёт его сюда `set_market_report_reader`.

Порт видит байты файла, который загрузил руководитель отдела, и отвечает снимком за период:
по отелю и по конкурентной группе — загрузка, средняя цена ночи, доход на номер — и индексы.
Где хранить снимок и кому его показывать, решает модуль `sales`; файл не хранится, а модели
числа не уходят (spec 0100 §8).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Final, Protocol

# Потолок файла отчёта: месячный отчёт с разбивкой по дням — сотни килобайт.
MARKET_REPORT_MAX_BYTES: Final = 5 * 1024 * 1024
_HUNDRED: Final = Decimal(100)
_INDEX_STEP: Final = Decimal("0.1")


class MarketReportFormatError(ValueError):
    """Файл не разобран: не тот формат, нет колонки, число не число, период наоборот.

    Текст — по-русски для менеджера: кабинет показывает его как есть.
    """


class MarketReportReaderNotConfiguredError(RuntimeError):
    """Composition root не положил адаптер — программная ошибка сборки процесса."""


@dataclass(frozen=True)
class MarketFigures:
    """Показатели одной стороны за период: загрузка в процентах, цена ночи и доход на номер —
    в валюте отчёта; все три — с двумя знаками после запятой, меньше 10¹⁰."""

    occupancy: Decimal
    adr: Decimal
    revpar: Decimal


@dataclass(frozen=True)
class MarketSnapshot:
    """Снимок отчёта за период `[period_start, period_end]` (обе даты включительно).

    Индексы — отель к рынку × 100: 100 — наравне с рынком, выше — лучше рынка. Адаптер берёт их
    из файла, если они там есть, иначе считает `market_index`.
    """

    period_start: date
    period_end: date
    currency: str
    hotel: MarketFigures
    market: MarketFigures
    occupancy_index: Decimal
    adr_index: Decimal
    revpar_index: Decimal


def market_index(hotel: Decimal, market: Decimal) -> Decimal:
    """Индекс отеля к рынку с одним знаком после запятой; у рынка ноль — индекса нет (0)."""
    if market <= 0:
        return Decimal(0)
    return (hotel * _HUNDRED / market).quantize(_INDEX_STEP, rounding=ROUND_HALF_UP)


class MarketReportPort(Protocol):
    """Разбор файла отчёта о рынке.

    Контракт (общие тесты — `tests/test_market_report_port.py`):
    - `read_report` правильного файла — `MarketSnapshot`; период начинается не позже конца,
      загрузка — от 0 до 100, цена и доход — не отрицательные, числа — с двумя знаками после
      запятой и меньше 10¹⁰, валюта — три заглавные буквы;
    - файл не того формата, без нужного поля или с неверным числом — `MarketReportFormatError`
      с причиной; частичного снимка нет;
    - файл больше `MARKET_REPORT_MAX_BYTES` — тоже `MarketReportFormatError`;
    - `check` — health адаптера: `True`, если готов разбирать.
    """

    backend: str

    def read_report(self, data: bytes) -> MarketSnapshot: ...

    async def check(self) -> bool: ...


_reader: MarketReportPort | None = None


def set_market_report_reader(reader: MarketReportPort) -> None:
    """Положить адаптер процесса. Зовёт только composition root (и тесты)."""
    global _reader
    _reader = reader


def get_market_report_reader() -> MarketReportPort:
    """Адаптер процесса; не положен — `MarketReportReaderNotConfiguredError`."""
    if _reader is None:
        raise MarketReportReaderNotConfiguredError(
            "market report reader is not configured: composition root must call "
            "set_market_report_reader()"
        )
    return _reader


def market_report_reader_or_none() -> MarketReportPort | None:
    """То же без исключения — тестам, которым нужно вернуть прежний адаптер."""
    return _reader
