"""Контрактные тесты порта отчёта о рынке (R-7, ADR-007, spec 0100 §8, §12).

Канон — `tests/test_file_storage_port.py`: один набор на ВСЕ адаптеры порта. У адаптера
в `ADAPTERS` — сам адаптер и способ собрать его файл из чисел: у Fake это простой CSV, у
адаптера файла STR (#1525 п. 3) — файл по образцу отчёта. Новый адаптер — строкой в `ADAPTERS`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pytest

from hospitality.integrations.market_report import (
    FakeMarketReportAdapter,
    build_market_report_reader,
)
from hospitality.integrations.market_report.fake import COLUMNS
from hospitality.shared.ports.market_report import (
    MARKET_REPORT_MAX_BYTES,
    MarketReportFormatError,
    MarketReportPort,
    market_index,
)

NOVEMBER: dict[str, str] = {
    "period_start": "2026-11-01",
    "period_end": "2026-11-30",
    "currency": "KZT",
    "hotel_occupancy": "72.5",
    "hotel_adr": "45000",
    "hotel_revpar": "32625",
    "market_occupancy": "68",
    "market_adr": "42000",
    "market_revpar": "28560",
}


@dataclass(frozen=True)
class Reader:
    port: MarketReportPort
    file: Callable[[dict[str, str]], bytes]
    broken: bytes  # файл, который адаптер обязан отвергнуть целиком


def _csv(values: dict[str, str]) -> bytes:
    names = [n for n in COLUMNS if n in values]
    return (",".join(names) + "\n" + ",".join(values[n] for n in names) + "\n").encode()


def _fake() -> Reader:
    return Reader(port=FakeMarketReportAdapter(), file=_csv, broken=b"\x89PNG\r\n\x1a\n")


ADAPTERS = {"fake": _fake}


@pytest.fixture(params=sorted(ADAPTERS))
def reader(request: pytest.FixtureRequest) -> Reader:
    return ADAPTERS[request.param]()


def test_reads_period_figures_and_indices(reader: Reader) -> None:
    snapshot = reader.port.read_report(reader.file(NOVEMBER))
    assert (snapshot.period_start, snapshot.period_end) == (date(2026, 11, 1), date(2026, 11, 30))
    assert snapshot.currency == "KZT"
    assert snapshot.hotel.occupancy == Decimal("72.50")
    assert snapshot.market.adr == Decimal("42000.00")
    assert snapshot.occupancy_index == Decimal("106.6")
    assert snapshot.adr_index == Decimal("107.1")
    assert snapshot.revpar_index == Decimal("114.2")


@pytest.mark.parametrize(
    "change",
    [
        {"hotel_adr": "много"},
        {"market_occupancy": "120"},
        {"hotel_revpar": "-1"},
        {"hotel_adr": "1e12"},
        {"period_end": "2026-10-31"},
        {"period_end": "2027-12-01"},
        {"period_start": "01.11.2026"},
        {"currency": "тенге"},
    ],
)
def test_wrong_value_refuses_whole_file(reader: Reader, change: dict[str, str]) -> None:
    with pytest.raises(MarketReportFormatError):
        reader.port.read_report(reader.file(NOVEMBER | change))


def test_missing_field_is_named(reader: Reader) -> None:
    values = {k: v for k, v in NOVEMBER.items() if k != "market_revpar"}
    with pytest.raises(MarketReportFormatError, match="market_revpar"):
        reader.port.read_report(reader.file(values))


def test_foreign_and_oversized_files_refused(reader: Reader) -> None:
    with pytest.raises(MarketReportFormatError):
        reader.port.read_report(reader.broken)
    with pytest.raises(MarketReportFormatError):
        reader.port.read_report(b"x" * (MARKET_REPORT_MAX_BYTES + 1))


async def test_check(reader: Reader) -> None:
    assert await reader.port.check() is True


def test_market_index_rounds_and_survives_empty_market() -> None:
    assert market_index(Decimal("50"), Decimal("40")) == Decimal("125.0")
    assert market_index(Decimal("1"), Decimal("3")) == Decimal("33.3")
    assert market_index(Decimal("10"), Decimal("0")) == Decimal("0")


def test_fake_reads_excel_semicolon_file_with_decimal_comma() -> None:
    names = ";".join(COLUMNS)
    row = "2026-11-01;2026-11-30;kzt;72,5;45 000;32625;68;42000;28560"
    snapshot = FakeMarketReportAdapter().read_report(f"\ufeff{names}\n{row}\n".encode())
    assert snapshot.currency == "KZT"
    assert snapshot.hotel.occupancy == Decimal("72.50")
    assert snapshot.hotel.adr == Decimal("45000.00")


def test_build_gives_fake() -> None:
    assert build_market_report_reader().backend == "fake"
