"""«Подтянуть из Opera» на базе (spec 0103 §7, §11 «Импорт»; ADR-034 §3): суммы отчёта оплат
в колонке «Опера», повтор без удвоения, «изменено вручную», вид бланка ставит сервер, отказы.

В корне `tests/`, а не в тестах модуля: порт PMS здесь — Fake-адаптер (`integrations/`), а тесты
модуля его импортировать не вправе (контракт import-linter). Отель и сотрудники — фикстуры
модуля (`modules/shift_handover/tests/conftest.py`), банки и коды — выдуманные (§9).
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.shift_handover import api as handover_api
from hospitality.modules.shift_handover.tests.conftest import (  # noqa: F401  (фикстуры)
    PAST,
    Hotel,
    configure,
    fill,
    frozen_now,
    hotel,
)
from hospitality.platform.shift_handover_config import ShiftHandoverConfig
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.ports.pms import PmsPaymentRow, pms_or_none, set_pms
from hospitality.shared.tenancy import tenant_context

CODES = {"VA": "Банк Альфа", "VA2": "Банк Альфа", "MC": "Банк Бета"}  # у «Гаммы» кода нет
TAKEN_AT = datetime(2026, 12, 1, 14, 55, tzinfo=UTC)
OTHER_HOTEL = uuid.UUID(int=1)


@pytest.fixture
def pms() -> Iterator[FakePmsAdapter]:
    """Fake-адаптер в порту на время теста; прежний — обратно (канон `tests/test_pms_sync.py`)."""
    previous = pms_or_none()
    adapter = FakePmsAdapter()
    set_pms(adapter)
    try:
        yield adapter
    finally:
        if previous is not None:
            set_pms(previous)


def report(pms: FakePmsAdapter, hotel: Hotel, **amounts: str) -> None:
    rows = [
        PmsPaymentRow(payment_code=code, amount=Decimal(value)) for code, value in amounts.items()
    ]
    pms.set_payment_totals(hotel.tenant_id, rows, business_date=PAST, taken_at=TAKEN_AT)


async def refused(call: Any) -> tuple[str, str | None]:
    with pytest.raises(AppError) as caught:
        await call
    details = caught.value.details or [{}]
    return caught.value.code, details[0].get("problem")


async def opened(hotel: Hotel, *, codes: dict[str, str] | None = CODES) -> uuid.UUID:
    if codes is not None:
        await configure(hotel.tenant_id, pms_payment_codes=codes)
    with tenant_context(hotel.tenant_id):
        return (await handover_api.open_handover(hotel.desk, PAST, "day")).id


async def pull(hotel: Hotel, handover_id: uuid.UUID) -> handover_api.HandoverRead:
    with tenant_context(hotel.tenant_id):
        return await handover_api.pull_from_pms(hotel.desk, handover_id)


async def freeze(hotel: Hotel, handover_id: uuid.UUID) -> handover_api.HandoverRead:
    with tenant_context(hotel.tenant_id):
        return await handover_api.freeze(hotel.desk, handover_id)


async def test_pull_fills_the_opera_column_and_a_repeat_replaces_it(
    hotel: Hotel, pms: FakePmsAdapter
) -> None:
    handover_id = await opened(hotel)
    await fill(hotel, handover_id, {"pms.Банк Гамма": "10", "terminal.Банк Альфа": "5"})
    report(pms, hotel, VA="3900000.40", VA2="12780", MC="268450", CA="968200")

    read = await pull(hotel, handover_id)

    revision = read.revision
    assert revision.kind is handover_api.SheetKind.MISMATCH
    assert (revision.pms_business_date, revision.pms_taken_at) == (PAST, TAKEN_AT)
    assert revision.values["pms.Банк Альфа"] == Decimal("3912780.40")  # VA + VA2
    assert revision.values["pms.Банк Бета"] == Decimal("268450.00")
    # Банк без кода — как вписали руками; код без банка (наличные) в колонку не идёт.
    assert revision.values["pms.Банк Гамма"] == Decimal("10.00")
    assert revision.values["terminal.Банк Альфа"] == Decimal("5.00")
    assert revision.pms_report_fields == ("pms.Банк Альфа", "pms.Банк Бета")
    assert revision.numbers.pms_total == Decimal("4181240.40")

    # Повтор — новый отчёт целиком; у банка с кодом, но без оплат за день, — ноль; строк не больше.
    report(pms, hotel, VA="100")
    again = (await pull(hotel, handover_id)).revision
    assert again.values["pms.Банк Альфа"] == Decimal("100.00")
    assert again.values["pms.Банк Бета"] == Decimal("0.00")
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            lines = await session.scalar(text("SELECT count(*) FROM handover_lines"))
    assert lines == 4  # три банка Opera и терминал «Альфы»


async def test_hand_edit_is_marked_and_the_kind_is_the_servers(
    hotel: Hotel, pms: FakePmsAdapter
) -> None:
    handover_id = await opened(hotel)
    report(pms, hotel, VA="1000", MC="500")
    await pull(hotel, handover_id)

    edited = await fill(hotel, handover_id, {"pms.Банк Альфа": "990"})
    assert edited.revision.pms_report_fields == ("pms.Банк Бета",)
    with tenant_context(hotel.tenant_id):
        change = handover_api.FieldChange(name="kind", value="match")
        assert await refused(handover_api.save_field(hotel.desk, handover_id, change)) == (
            "ERR-HANDOVER-002",
            None,
        )


async def test_freeze_puts_match_when_everything_agrees_and_keeps_the_opera_sums(
    hotel: Hotel, pms: FakePmsAdapter
) -> None:
    handover_id = await opened(hotel)
    report(pms, hotel, VA="1000", MC="500")
    await pull(hotel, handover_id)
    values = {
        "terminal.Банк Альфа": "900",
        "terminal.Банк Бета": "500",
        "refund_card": "100",
        "count.1000": "5",
        "x_cash": "5000",
    }
    await fill(hotel, handover_id, values)

    frozen = (await freeze(hotel, handover_id)).revision

    assert frozen.kind is handover_api.SheetKind.MATCH
    assert frozen.values["pms.Банк Альфа"] == Decimal("1000.00")  # основание вида — в редакции
    assert frozen.values["x_cash"] == Decimal("5000.00")
    assert frozen.numbers.card_total == Decimal("1500.00")
    assert len(frozen.content_sha256 or "") == 64

    # «Исправить» — снова черновик «Не сходится» с отметкой отчёта; вид поставит фиксация.
    with tenant_context(hotel.tenant_id):
        draft = (await handover_api.reopen(hotel.desk, handover_id, "")).revision
    assert draft.kind is handover_api.SheetKind.MISMATCH
    assert (draft.pms_taken_at, draft.pms_report_fields) == (TAKEN_AT, frozen.pms_report_fields)


@pytest.mark.parametrize(
    "values",
    [
        {"terminal.Банк Альфа": "990"},  # по карте не объяснено
        {"terminal.Банк Альфа": "990", "other": "10", "note": "Чаевые"},  # объяснено «Другим»
        {"terminal.Банк Альфа": "1000", "note": "Касса сверена"},  # примечание бланк не спрячет
        {"terminal.Банк Альфа": "1000", "count.1000": "5", "x_cash": "4000"},  # излишек
        {"coins": "200"},  # Opera без терминала: проверки по карте нет
    ],
)
async def test_freeze_keeps_mismatch_when_the_sheet_has_something_to_show(
    hotel: Hotel, pms: FakePmsAdapter, values: dict[str, str]
) -> None:
    handover_id = await opened(hotel)
    report(pms, hotel, VA="1000", MC="0")
    await pull(hotel, handover_id)
    await fill(hotel, handover_id, values)

    frozen = (await freeze(hotel, handover_id)).revision

    assert frozen.kind is handover_api.SheetKind.MISMATCH


async def test_pull_is_refused_without_codes_report_or_draft(
    hotel: Hotel, pms: FakePmsAdapter
) -> None:
    handover_id = await opened(hotel, codes=None)
    report(pms, hotel, VA="1000")
    assert await refused(pull(hotel, handover_id)) == ("ERR-HANDOVER-006", "not_configured")

    await configure(hotel.tenant_id, pms_payment_codes=CODES)
    fresh = FakePmsAdapter()
    fresh.set_payment_totals(OTHER_HOTEL, [], business_date=PAST)  # отчёт есть, но чужой
    set_pms(fresh)
    assert await refused(pull(hotel, handover_id)) == ("ERR-HANDOVER-006", "no_report")

    set_pms(pms)
    await freeze(hotel, handover_id)
    assert await refused(pull(hotel, handover_id)) == ("ERR-HANDOVER-002", None)
    with tenant_context(hotel.tenant_id):
        assert await refused(handover_api.pull_from_pms(hotel.maid, handover_id)) == (
            "ERR-HANDOVER-001",
            None,
        )


@pytest.mark.parametrize(
    ("codes", "reason"),
    [
        ({"VA": "Банк Дельта"}, "not on the blank"),
        ({" VA": "Банк Альфа"}, "payment code"),
        ({"V" * 21: "Банк Альфа"}, "payment code"),
        ({f"C{n}": "Банк Альфа" for n in range(33)}, "at most 32"),
    ],
)
def test_payment_codes_must_point_to_banks_of_the_blank(codes: dict[str, str], reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        ShiftHandoverConfig(banks=("Банк Альфа",), pms_payment_codes=codes)
