"""Контрактные тесты порта PMS: отчёт оплат за бизнес-дату (spec 0103 §7, ADR-007, R-7).

Своим файлом рядом с общим набором `tests/test_pms_port.py` (тот же канон
`tests/test_file_storage_port.py`): четвёртый файл адаптера, его типы и Fake. Приём отчёта
адаптером Opera — #1567 (ждёт образца файла), до него набор оплат идёт на Fake, а Opera
проверяет одно: «отчётов ещё не было». Адаптер, принимающий отчёт, — строкой
в `_PAYMENTS_ADAPTERS`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from hospitality.integrations.pms import FakePmsAdapter, OperaReportPmsAdapter
from hospitality.shared.ports.pms import (
    PmsPaymentRow,
    PmsPaymentTotals,
    PmsPort,
)

_HOTEL = uuid.UUID("11111111-2222-3333-4444-555555555555")
_OTHER_HOTEL = uuid.UUID("66666666-7777-8888-9999-000000000000")
_DAY = date(2026, 12, 23)


def _rows(**amounts: str) -> list[PmsPaymentRow]:
    return [
        PmsPaymentRow(payment_code=code, amount=Decimal(value)) for code, value in amounts.items()
    ]


ADAPTERS: dict[str, Callable[[], PmsPort]] = {
    "fake": FakePmsAdapter,
    "opera_report": lambda: OperaReportPmsAdapter(max_guests=20),
}
# Адаптеры, принимающие отчёт оплат: Opera — строкой сюда в #1567.
_PAYMENTS_ADAPTERS = ("fake",)


@pytest.fixture(params=sorted(ADAPTERS))
def port(request: pytest.FixtureRequest) -> PmsPort:
    return ADAPTERS[request.param]()


async def test_no_payments_report_yet_is_none(port: PmsPort) -> None:
    assert await port.fetch_payment_totals(_HOTEL) is None


@pytest.fixture(params=_PAYMENTS_ADAPTERS)
def fake(request: pytest.FixtureRequest) -> FakePmsAdapter:
    adapter = ADAPTERS[request.param]()
    assert isinstance(adapter, FakePmsAdapter)
    return adapter


async def test_published_payments_come_back(fake: FakePmsAdapter) -> None:
    rows = _rows(VA="3912780.40", MC="268450", CA="-1500.5")
    fake.set_payment_totals(_HOTEL, rows, business_date=_DAY)

    totals = await fake.fetch_payment_totals(_HOTEL)

    assert totals is not None
    assert totals.rows == tuple(rows)
    assert totals.business_date == _DAY
    assert totals.taken_at.utcoffset() == timedelta(0)


async def test_payments_report_is_replaced_whole(fake: FakePmsAdapter) -> None:
    fake.set_payment_totals(_HOTEL, _rows(VA="100", MC="50"), business_date=_DAY)
    fake.set_payment_totals(_HOTEL, _rows(VA="70"), business_date=_DAY + timedelta(days=1))

    totals = await fake.fetch_payment_totals(_HOTEL)
    assert totals is not None
    assert (totals.business_date, totals.rows) == (_DAY + timedelta(days=1), tuple(_rows(VA="70")))


async def test_payments_and_other_files_do_not_touch_each_other(fake: FakePmsAdapter) -> None:
    fake.set_payment_totals(_HOTEL, _rows(VA="100"), business_date=_DAY)
    fake.publish(_HOTEL)
    fake.set_arrivals(_HOTEL, [])

    assert await fake.fetch_payment_totals(_HOTEL) is not None
    fresh = FakePmsAdapter()
    fresh.publish(_HOTEL)
    assert await fresh.fetch_payment_totals(_HOTEL) is None


async def test_tenants_do_not_see_each_others_payments(fake: FakePmsAdapter) -> None:
    fake.set_payment_totals(_HOTEL, _rows(VA="100"), business_date=_DAY)

    assert await fake.fetch_payment_totals(_OTHER_HOTEL) is None
    fake.set_payment_totals(_OTHER_HOTEL, [], business_date=_DAY)
    totals = await fake.fetch_payment_totals(_HOTEL)
    assert totals is not None
    assert totals.rows == tuple(_rows(VA="100"))


def test_fake_payments_keep_given_time() -> None:
    moment = datetime(2026, 12, 24, 1, 5, tzinfo=UTC)
    totals = FakePmsAdapter().set_payment_totals(_HOTEL, [], business_date=_DAY, taken_at=moment)
    assert totals.taken_at == moment


# --- Строка и отчёт проверяют себя -------------------------------------------


@pytest.mark.parametrize(
    ("code", "amount"),
    [
        ("", "1"),
        (" VA", "1"),
        ("V" * 21, "1"),
        ("VA", "1.005"),  # третий знак после запятой
        ("VA", "NaN"),
        ("VA", "Infinity"),
        ("VA", "1000000000000"),  # не ляжет в NUMERIC(14,2)
    ],
)
def test_payment_row_rejects_what_the_cash_line_cannot_hold(code: str, amount: str) -> None:
    with pytest.raises(ValueError, match="payment_code|amount"):
        PmsPaymentRow(payment_code=code, amount=Decimal(amount))


def test_payment_row_takes_refunds_and_whole_amounts() -> None:
    assert PmsPaymentRow(payment_code="VA", amount=Decimal("-41000.25")).amount < 0
    assert PmsPaymentRow(payment_code="V" * 20, amount=Decimal("1E+3")).amount == 1000


def test_payments_report_rejects_repeated_code() -> None:
    with pytest.raises(ValueError, match="repeats"):
        PmsPaymentTotals(
            business_date=_DAY,
            taken_at=datetime(2026, 12, 24, 1, 0, tzinfo=UTC),
            rows=(*_rows(VA="1"), *_rows(VA="2")),
        )


@pytest.mark.parametrize(
    "taken_at",
    [
        datetime(2026, 12, 24, 1, 0),  # noqa: DTZ001 — наивное время и есть суть теста
        datetime(2026, 12, 24, 1, 0, tzinfo=timezone(timedelta(hours=5))),
    ],
)
def test_payments_report_time_must_be_utc(taken_at: datetime) -> None:
    with pytest.raises(ValueError, match="UTC"):
        PmsPaymentTotals(business_date=_DAY, taken_at=taken_at, rows=())
