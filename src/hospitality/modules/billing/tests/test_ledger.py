"""Тариф, ведомость и отметки (spec 0097 §2.2–2.4, §5 п. 2–4): порядок, неизменяемость,
изоляция отелей. «Сейчас» — 10 февраля 2027 в Алматы (`clock`)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from hospitality.modules.billing import api as billing_api
from hospitality.modules.billing.tests.conftest import (
    FEBRUARY,
    JANUARY,
    Clock,
    january_plan,
    make_hotel,
    plan,
    usage,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

ISSUED = billing_api.StatementMarkKind.ISSUED
PAID = billing_api.StatementMarkKind.PAID


async def _refused(code: str, call: object) -> None:
    with pytest.raises(AppError) as error:
        await call  # type: ignore[misc]
    assert error.value.code == code


async def test_month_window_follows_the_hotel_midnights(hotel: uuid.UUID, clock: Clock) -> None:
    with tenant_context(hotel):
        window = await billing_api.month_window(JANUARY)

    assert (window.start, window.end) == (
        datetime(2026, 12, 31, 19, tzinfo=UTC),
        datetime(2027, 1, 31, 19, tzinfo=UTC),
    )
    assert window.hotel_today == date(2027, 2, 10)


async def test_plan_starts_no_earlier_than_this_month_and_latest_wins(
    hotel: uuid.UUID, clock: Clock
) -> None:
    with tenant_context(hotel):
        await _refused(billing_api.ERR_BILLING_MONTH_REFUSED, billing_api.add_plan(plan(JANUARY)))
        await billing_api.add_plan(plan(FEBRUARY, note="первая запись"))
        corrected = await billing_api.add_plan(plan(FEBRUARY, room_count=42))
        april = await billing_api.add_plan(plan(date(2027, 4, 1), room_count=50))

        assert await billing_api.plan_for_month(JANUARY) is None
        assert await billing_api.plan_for_month(FEBRUARY) == corrected
        assert await billing_api.plan_for_month(date(2027, 3, 1)) == corrected
        assert await billing_api.plan_for_month(date(2027, 9, 1)) == april
        assert [found.room_count for found in await billing_api.list_plans()] == [50, 42, 40]


async def test_statement_only_for_a_finished_countable_month_with_a_plan(
    hotel: uuid.UUID, clock: Clock
) -> None:
    with tenant_context(hotel):
        await _refused(
            billing_api.ERR_BILLING_NO_PLAN,
            billing_api.compose_statement(JANUARY, await usage()),
        )
    await january_plan(hotel, clock)
    with tenant_context(hotel):
        await _refused(
            billing_api.ERR_BILLING_MONTH_REFUSED,
            billing_api.compose_statement(FEBRUARY, await usage(FEBRUARY)),
        )
        # Сообщения 31 декабря (19:00 UTC — полночь 1 января в Алматы) удаляются сроком
        # хранения (90 дней) 31 марта: с этого момента январь неполон, хотя кончился
        # меньше 90 дней назад.
        for refused_at in (
            datetime(2027, 3, 31, 19, 1, tzinfo=UTC),
            datetime(2027, 6, 1, tzinfo=UTC),
        ):
            clock.now = refused_at
            await _refused(
                billing_api.ERR_BILLING_MONTH_REFUSED,
                billing_api.compose_statement(JANUARY, await usage()),
            )
        clock.now = datetime(2027, 2, 10, 6, tzinfo=UTC)
        with pytest.raises(ValueError, match="не за окно"):
            await billing_api.compose_statement(JANUARY, await usage(FEBRUARY))
        assert await billing_api.list_statements() == []


async def test_correction_is_a_new_revision_with_a_reason(hotel: uuid.UUID, clock: Clock) -> None:
    await january_plan(hotel, clock)
    with tenant_context(hotel):
        first = await billing_api.compose_statement(JANUARY, await usage())
        await _refused(
            billing_api.ERR_BILLING_STATEMENT_REFUSED,
            billing_api.compose_statement(JANUARY, await usage(llm={"guest": "50"})),
        )
        second = await billing_api.compose_statement(
            JANUARY, await usage(llm={"guest": "50"}), reason="  пересчёт расхода  "
        )
        statements = await billing_api.list_statements()
        current = await billing_api.current_statement(JANUARY)

    assert (first.revision, first.total, first.reason) == (1, Decimal("45000.00"), None)
    assert first.tariff.room_count == 40
    assert [line.amount for line in first.lines] == [Decimal("40000.00"), Decimal("5000.00")]
    assert (second.revision, second.total, second.reason) == (
        2,
        Decimal("55000.00"),
        "пересчёт расхода",
    )
    assert statements == [second, first]
    assert current == second


async def test_database_refuses_to_change_ledger_rows(hotel: uuid.UUID, clock: Clock) -> None:
    await january_plan(hotel, clock)
    with tenant_context(hotel):
        await billing_api.compose_statement(JANUARY, await usage())
        await billing_api.mark_statement(JANUARY, ISSUED)
        for table, column in (
            ("billing_plans", "room_count"),
            ("billing_statements", "revision"),
            ("billing_statement_marks", "note"),
        ):
            value = "'правка'" if column == "note" else "0"
            with pytest.raises(DBAPIError, match="permission denied"):
                async with session_scope() as session:
                    await session.execute(text(f"UPDATE {table} SET {column} = {value}"))  # noqa: S608
        statement = await billing_api.current_statement(JANUARY)

    assert statement is not None
    assert (statement.revision, statement.tariff.room_count) == (1, 40)


async def test_marks_go_in_order_once_per_revision(hotel: uuid.UUID, clock: Clock) -> None:
    await january_plan(hotel, clock)
    with tenant_context(hotel):
        await _refused(
            billing_api.ERR_BILLING_STATEMENT_REFUSED, billing_api.mark_statement(JANUARY, ISSUED)
        )
        await billing_api.compose_statement(JANUARY, await usage())
        await _refused(
            billing_api.ERR_BILLING_STATEMENT_REFUSED, billing_api.mark_statement(JANUARY, PAID)
        )
        _, issued_now = await billing_api.mark_statement(JANUARY, ISSUED, note="счёт 1")
        _, issued_again = await billing_api.mark_statement(JANUARY, ISSUED, note="другой")
        paid, paid_now = await billing_api.mark_statement(JANUARY, PAID)
        corrected = await billing_api.compose_statement(JANUARY, await usage(), reason="ошибка")
        first = (await billing_api.list_statements())[1]

    assert (issued_now, issued_again, paid_now) == (True, False, True)
    assert [(mark.kind, mark.note) for mark in paid.marks] == [(ISSUED, "счёт 1"), (PAID, None)]
    assert paid.marked_at(PAID) is not None
    # Отметки принадлежат редакции: исправленная начинает без них.
    assert corrected.marks == []
    assert first.marks == paid.marks


async def test_other_hotel_sees_no_plans_or_statements(hotel: uuid.UUID, clock: Clock) -> None:
    await january_plan(hotel, clock)
    with tenant_context(hotel):
        await billing_api.compose_statement(JANUARY, await usage())
    neighbour = await make_hotel("billing-neighbour")

    with tenant_context(neighbour):
        assert await billing_api.list_plans() == []
        assert await billing_api.list_statements() == []
        assert await billing_api.current_statement(JANUARY) is None


async def test_statement_file_opens_in_excel_and_carries_lines_and_counters(
    hotel: uuid.UUID, clock: Clock
) -> None:
    await january_plan(hotel, clock)
    with tenant_context(hotel):
        await billing_api.compose_statement(JANUARY, await usage())
        statement, _ = await billing_api.mark_statement(JANUARY, ISSUED)

    data = billing_api.statement_csv(statement, hotel_name="-Отель")
    content = data.decode("utf-8-sig")

    assert data.startswith(b"\xef\xbb\xbf")
    assert '"Отель";"\'-Отель"' in content
    assert '"Месяц";"2027-01"' in content
    assert '"Номерной фонд, номеров";"40";"1000,00";"40000,00"' in content
    assert '"Расход на модель сверх включённого, $";"10,00";"500,00";"5000,00"' in content
    assert '"Итого";"";"";"45000,00"' in content
    assert '"Учётки персонала";"9"' in content
    issued = statement.marked_at(ISSUED)
    assert issued is not None
    assert f'"Выставлен";"{issued:%Y-%m-%d}"' in content
    assert '"Оплачен";""' in content
