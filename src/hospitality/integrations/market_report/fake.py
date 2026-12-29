"""Fake-адаптер отчёта о рынке (ADR-007, spec 0100 §8): простой CSV вместо файла STR.

Обычный адаптер порта `MarketReportPort`: тот же контракт и те же контрактные тесты, что у
адаптера файла STR (#1525 п. 3). Файл — строка заголовка и одна строка чисел:

    period_start,period_end,currency,hotel_occupancy,hotel_adr,hotel_revpar,
    market_occupancy,market_adr,market_revpar

Разделитель — запятая или точка с запятой (так сохраняет Excel в русской локали; тогда
десятичная запятая допустима). Даты — ГГГГ-ММ-ДД, загрузка — в процентах. Индексы адаптер
считает сам (`market_index`). Для тестов, dev, staging и показа: числа — те, что в файле,
кабинет пишет плашку «Учебный режим».
"""

from __future__ import annotations

import csv
import io
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Final

from hospitality.shared.ports.market_report import (
    MARKET_REPORT_MAX_BYTES,
    MarketFigures,
    MarketReportFormatError,
    MarketSnapshot,
    market_index,
)

COLUMNS: Final = (
    "period_start",
    "period_end",
    "currency",
    "hotel_occupancy",
    "hotel_adr",
    "hotel_revpar",
    "market_occupancy",
    "market_adr",
    "market_revpar",
)
_MAX_PERIOD_DAYS: Final = 366
_CENT: Final = Decimal("0.01")


class FakeMarketReportAdapter:
    backend = "fake"

    def read_report(self, data: bytes) -> MarketSnapshot:
        if len(data) > MARKET_REPORT_MAX_BYTES:
            raise MarketReportFormatError("Файл больше 5 МБ.")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise MarketReportFormatError("Файл не похож на CSV в кодировке UTF-8.") from None
        lines = [line for line in text.splitlines() if line.strip()]
        if len(lines) != 2:
            raise MarketReportFormatError("Нужны строка заголовка и одна строка чисел.")
        delimiter = ";" if ";" in lines[0] else ","
        rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter))
        header = [name.strip().lower() for name in rows[0]]
        missing = [name for name in COLUMNS if name not in header]
        if missing:
            raise MarketReportFormatError(f"Нет колонки: {', '.join(missing)}.")
        if len(rows[1]) != len(header):
            raise MarketReportFormatError("В строке чисел другое число колонок, чем в заголовке.")
        values = {name: value.strip() for name, value in zip(header, rows[1], strict=True)}
        start, end = _date(values, "period_start"), _date(values, "period_end")
        if end < start:
            raise MarketReportFormatError("Конец периода раньше начала.")
        if (end - start).days >= _MAX_PERIOD_DAYS:
            raise MarketReportFormatError("Период длиннее года.")
        currency = values["currency"].upper()
        if len(currency) != 3 or not currency.isalpha():
            raise MarketReportFormatError("Валюта — три буквы, например KZT.")
        hotel = _figures(values, "hotel", comma=delimiter == ";")
        market = _figures(values, "market", comma=delimiter == ";")
        return MarketSnapshot(
            period_start=start,
            period_end=end,
            currency=currency,
            hotel=hotel,
            market=market,
            occupancy_index=market_index(hotel.occupancy, market.occupancy),
            adr_index=market_index(hotel.adr, market.adr),
            revpar_index=market_index(hotel.revpar, market.revpar),
        )

    async def check(self) -> bool:
        return True


def _date(values: dict[str, str], name: str) -> date:
    try:
        return date.fromisoformat(values[name])
    except ValueError:
        raise MarketReportFormatError(f"{name}: дата не в виде ГГГГ-ММ-ДД.") from None


def _number(values: dict[str, str], name: str, *, comma: bool) -> Decimal:
    raw = values[name].replace(" ", "").replace("\u00a0", "")
    if comma:
        raw = raw.replace(",", ".")
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise MarketReportFormatError(f"{name}: не число.") from None
    if not number.is_finite() or number < 0:
        raise MarketReportFormatError(f"{name}: число не может быть отрицательным.")
    if number >= Decimal("1e10"):
        raise MarketReportFormatError(f"{name}: слишком большое число.")
    return number.quantize(_CENT, rounding=ROUND_HALF_UP)


def _figures(values: dict[str, str], side: str, *, comma: bool) -> MarketFigures:
    occupancy = _number(values, f"{side}_occupancy", comma=comma)
    if occupancy > 100:
        raise MarketReportFormatError(f"{side}_occupancy: загрузка больше 100 %.")
    return MarketFigures(
        occupancy=occupancy,
        adr=_number(values, f"{side}_adr", comma=comma),
        revpar=_number(values, f"{side}_revpar", comma=comma),
    )
