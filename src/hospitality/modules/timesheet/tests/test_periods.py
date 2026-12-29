"""Месяц табеля (spec 0096 §6, §10; #1477): закрытие с ждущими днями — отказ, закрытие паролем,
закрытый месяц не пересчитывается и не правится, повторное открытие с причиной, файл Excel
с исправлениями и «Закрыт {дата}, {кто}»."""

# ruff: noqa: F811

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, time, timedelta
from typing import Any

import pytest

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet.tests.conftest import Hotel, TerminalJournal
from hospitality.modules.timesheet.tests.test_days import MONDAY, ZONE, at, punch, week, worker
from hospitality.shared.errors import AppError
from hospitality.shared.ports.accounting.timesheet import TimesheetAccounting
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    FakeRateLimitRedis,
    fake_accounting,
    fake_file_storage,
)
from tests.passkey_authenticator import staff_member
from tests.test_staff_auth import PASSWORD

NOVEMBER = MONDAY.replace(day=1)
IP = "10.0.0.7"


@pytest.fixture
def shared_redis() -> Iterator[FakeRateLimitRedis]:
    """Один фейк Redis на тест: вызов подтверждения живёт между `begin` и `complete`
    (в CI живого Redis нет — канон `modules/memos/tests/conftest.fake_redis`)."""
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        yield fake


async def code(call: Any) -> str:
    with pytest.raises(AppError) as caught:
        await call
    return caught.value.code


async def test_month_closes_by_password_freezes_days_and_reopens_with_reason(
    hotel: Hotel,
    fake_time_clock: TerminalJournal,
    fake_file_storage: object,
    fake_accounting: TimesheetAccounting,
    shared_redis: FakeRateLimitRedis,
) -> None:
    employee_id = await worker(hotel)
    keeper = (await staff_member(hotel.tenant_id, "timesheet-hotel")).context
    with tenant_context(hotel.tenant_id):
        state = await timesheet_api.month_state(MONDAY)
        assert (state.month, state.ended, state.closed) == (NOVEMBER, True, False)
        assert state.pending_days > 0  # будни без отметок ждут решения
        assert await code(timesheet_api.begin_close(keeper, NOVEMBER)) == "ERR-TIMESHEET-004"
        today = datetime.now(ZONE).date()
        assert await code(timesheet_api.begin_close(keeper, today)) == "ERR-TIMESHEET-003"

        await timesheet_api.correct_day(
            timesheet_api.CorrectionCreate(
                employee_id=employee_id,
                kind=timesheet_api.CorrectionKind.ABSENCE,
                work_date=NOVEMBER,
                date_to=NOVEMBER.replace(day=30),
                code="ОТ",
                reason="Документ об отсутствии: отпуск, больничный, командировка",
            ),
            actor_user_id=keeper.user_id,
        )
        assert (await timesheet_api.month_state(NOVEMBER)).pending_days == 0
        request = await timesheet_api.begin_close(keeper, NOVEMBER)
        closed = await timesheet_api.complete_close(
            keeper,
            NOVEMBER,
            timesheet_api.PasswordAnswer(
                challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
            ),
        )
        assert closed.closed and closed.changed_by_id == keeper.user_id
        assert await code(timesheet_api.begin_close(keeper, NOVEMBER)) == "ERR-TIMESHEET-002"
        shift = timesheet_api.CorrectionCreate(
            employee_id=employee_id,
            kind=timesheet_api.CorrectionKind.TIME,
            work_date=MONDAY,
            came=time(9),
            left=time(18),
            reason="Забыл(а) отметиться",
        )
        assert await code(timesheet_api.correct_day(shift, actor_user_id=keeper.user_id)) == (
            "ERR-TIMESHEET-002"
        )
        exported = await timesheet_api.export_month(MONDAY, actor_user_id=keeper.user_id)
    sheet = json.loads(exported.content)
    assert sheet["closed_by"] and sheet["closed_on"] == today.isoformat()
    assert [row["change"] for row in sheet["corrections"]] == [
        "Причина отсутствия: ОТ, 01.11–30.11"
    ]

    # Отметка за закрытый месяц хранится, но день не пересчитывается.
    fake_time_clock.publish(hotel.tenant_id, [punch(at(MONDAY, 9)), punch(at(MONDAY, 18))])
    await timesheet_api.sync_punches()
    with tenant_context(hotel.tenant_id):
        assert await timesheet_api.recalculate_days(MONDAY, MONDAY + timedelta(days=6)) == 0
    assert (await week(hotel))[MONDAY].worked_minutes == 0

    with tenant_context(hotel.tenant_id):
        reopened = await timesheet_api.reopen_month(
            MONDAY, "Отпуск оформлен не с того дня", actor_user_id=keeper.user_id
        )
        journal = await timesheet_api.month_journal(NOVEMBER)
        assert await code(
            timesheet_api.reopen_month(MONDAY, "ещё раз", actor_user_id=keeper.user_id)
        ) == ("ERR-TIMESHEET-003")
    assert not reopened.closed
    assert [(entry.status, entry.reason) for entry in journal] == [
        (timesheet_api.PeriodStatus.CLOSED, None),
        (timesheet_api.PeriodStatus.OPEN, "Отпуск оформлен не с того дня"),
    ]
    # Повторное открытие пересчитало месяц: пришедшие отметки вошли в день.
    assert (await week(hotel))[MONDAY].worked_minutes == 480


async def test_months_of_other_hotel_are_separate(
    hotel: Hotel, other_hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    await worker(hotel)
    with tenant_context(other_hotel.tenant_id):
        state = await timesheet_api.month_state(MONDAY)
        assert await timesheet_api.month_journal(MONDAY) == []
    assert (state.pending_days, state.closed) == (0, False)
