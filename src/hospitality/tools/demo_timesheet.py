"""Табель демо-отеля (spec 0096 §8; #1477): выдуманные работники, графики и отметки для staging.

Живые ФИО и отметки — только на сервере отеля (ADR-006); на staging раздел «Табель» показывает
выдуманных работников, чтобы его можно было открыть и посмотреть. Люди, табельные номера
и номера терминала придуманы. Графики — пятидневка и «два через два»; каждому работнику —
график с первого числа месяца и номер в терминале.

Отметки — файлом Fake-источника через `timesheet_api.load_punch_file` (тот же путь, что
«Загрузить отметки» на вкладке «Сверка»): за последние `DEMO_PUNCH_DAYS` дней до вчера, от
начала графика работника, у демо-номеров, сопоставленных с работником. Отметки придуманы
и одни и те же при каждом запуске — повтор ничего не удваивает (ключ «терминал, номер,
время»); в них есть забытый уход, опоздание, прогул и задержка после смены, чтобы у вкладки
«Требует внимания» было что показать. Источник отеля не Fake (файл другой раскладки) или
порта нет — отметок нет, в лог причина.

Идемпотентно, как весь сид: работники и графики заводятся, только когда их у отеля нет
(заведённых руками на staging сид не трогает). Флаг раздела `timesheet_enabled` ставит не сид,
а `STAGING_ALL_FEATURES` (`tools/seed._enable_demo_sections`); доступ к разделу — отметка,
её ставит суперадмин в «Сотрудниках».
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Final

from hospitality.integrations.time_clock.fake import FILE_HEADER
from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.config import load_tenant_config
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.time_clock import time_clock_or_none
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

_DAY: Final = timesheet_api.ShiftSpec(start=time(9), end=time(18), break_minutes=60)
_LONG: Final = timesheet_api.ShiftSpec(start=time(8), end=time(20), break_minutes=60)
DEMO_SCHEDULES: Final = (
    timesheet_api.ScheduleFields(
        name="Пятидневка 09:00–18:00",
        kind=timesheet_api.ScheduleKind.WEEKLY,
        days=(_DAY, _DAY, _DAY, _DAY, _DAY, None, None),
    ),
    timesheet_api.ScheduleFields(
        name="Два через два 08:00–20:00",
        kind=timesheet_api.ScheduleKind.CYCLE,
        days=(_LONG, _LONG, None, None),
    ),
)
# (табельный номер, ФИО, должность, подразделение, номер графика, номер в терминале)
DEMO_EMPLOYEES: Final = (
    ("D-0001", "Сериков Данияр", "Администратор", "Служба приёма и размещения", 1, "101"),
    ("D-0002", "Ким Елена", "Администратор", "Служба приёма и размещения", 1, "102"),
    ("D-0003", "Абдрахманова Алия", "Горничная", "Хозяйственная служба", 0, "201"),
    ("D-0004", "Жумабаев Нурлан", "Техник", "Инженерная служба", 0, "301"),
    ("D-0005", "Оспанова Мадина", "Официант", "Ресторан", 1, "401"),
    ("D-0006", "Петров Игорь", "Бухгалтер", "Бухгалтерия", 0, "501"),
)
DEMO_PUNCH_DAYS: Final = 30
DEMO_TERMINAL: Final = "demo-entrance"
# Сид — не человек: в журнал загрузки отметок пишется нулевой id.
_SEED_ACTOR: Final = uuid.UUID(int=0)


async def seed_demo_timesheet(tenant_id: uuid.UUID) -> None:
    """Работники, графики, назначения и номера терминала (идемпотентно), затем отметки."""
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
    today = utc_now().astimezone(config.tzinfo).date()
    with tenant_context(tenant_id):
        if await timesheet_api.list_employees():
            logger.info("demo_timesheet_seed_skipped")
        else:
            await _seed_people(today.replace(day=1))
        await _seed_punches(today, config.tzinfo)


async def _seed_people(month_start: date) -> None:
    schedules = [
        await timesheet_api.create_schedule(fields, actor_user_id=None) for fields in DEMO_SCHEDULES
    ]
    for number, name, position, department, schedule, clock_id in DEMO_EMPLOYEES:
        employee = await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(
                personnel_number=number,
                full_name=name,
                position=position,
                department=department,
                hired_on=month_start.replace(year=month_start.year - 1),
            )
        )
        await timesheet_api.assign_schedule(
            timesheet_api.AssignmentCreate(
                employee_id=employee.id,
                schedule_id=schedules[schedule].id,
                valid_from=month_start,
            ),
            actor_user_id=None,
        )
        await timesheet_api.map_clock_id(clock_id, employee.id, actor_user_id=None)
    logger.info("demo_timesheet_seeded", employees=len(DEMO_EMPLOYEES))


async def _seed_punches(today: date, zone: tzinfo) -> None:
    demo_numbers = {clock_id for *_, clock_id in DEMO_EMPLOYEES}
    schedules = {item.id: item for item in await timesheet_api.list_schedules()}
    assignments: dict[uuid.UUID, list[timesheet_api.AssignmentRead]] = {}
    for assignment in await timesheet_api.list_assignments():
        assignments.setdefault(assignment.employee_id, []).append(assignment)
    rows: list[tuple[str, str, str, str]] = []
    for employee in await timesheet_api.list_employees():
        for number in set(employee.clock_user_ids) & demo_numbers:
            for day in (today - timedelta(days=back) for back in range(DEMO_PUNCH_DAYS, 0, -1)):
                shift = _shift(assignments.get(employee.id, []), schedules, day)
                if shift is not None:
                    rows.extend(_day_punches(number, day, shift, zone))
    if not rows:
        return
    if time_clock_or_none() is None:  # порт кладёт composition root — `seed.main`
        logger.info("demo_timesheet_punches_skipped", reason="no_time_clock")
        return
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(FILE_HEADER)
    writer.writerows(rows)
    try:
        loaded = await timesheet_api.load_punch_file(
            buffer.getvalue().encode(), actor_user_id=_SEED_ACTOR
        )
    except AppError as error:
        logger.info("demo_timesheet_punches_skipped", error_code=error.code)
        return
    logger.info("demo_timesheet_punches_seeded", in_file=loaded.in_file, added=loaded.added)


def _shift(
    assignments: list[timesheet_api.AssignmentRead],
    schedules: dict[uuid.UUID, timesheet_api.ScheduleRead],
    day: date,
) -> timesheet_api.ShiftSpec | None:
    current = [item for item in assignments if item.valid_from <= day]
    if not current:
        return None
    assignment = max(current, key=lambda item: item.valid_from)
    schedule = schedules.get(assignment.schedule_id)
    if schedule is None:
        return None
    if schedule.kind is timesheet_api.ScheduleKind.WEEKLY:
        return schedule.days[day.weekday()]
    first = assignment.cycle_start or assignment.valid_from
    return schedule.days[(day - first).days % len(schedule.days)]


def _day_punches(
    number: str, day: date, shift: timesheet_api.ShiftSpec, zone: tzinfo
) -> list[tuple[str, str, str, str]]:
    """Отметки смены с разбросом в несколько минут и редкими отклонениями — всегда одни и те же."""
    seed = int(number) * 31 + day.toordinal()
    if seed % 17 == 0:  # прогул: смены без отметок
        return []
    start = datetime.combine(day, shift.start, tzinfo=zone) + timedelta(minutes=seed % 7 - 4)
    if seed % 13 == 0:  # опоздание
        start += timedelta(minutes=25)
    end_day = day if shift.end > shift.start else day + timedelta(days=1)
    end = datetime.combine(end_day, shift.end, tzinfo=zone) + timedelta(minutes=seed % 5)
    if seed % 11 == 0:  # задержался после смены — «сверх графика»
        end += timedelta(minutes=90)
    punches = [(DEMO_TERMINAL, number, start.isoformat(), "in")]
    if seed % 19 != 0:  # иначе забыл отметить уход
        punches.append((DEMO_TERMINAL, number, end.isoformat(), "out"))
    return punches
