"""Табель демо-отеля (spec 0096 §8; #1477): выдуманные работники и графики для staging.

Живые ФИО и отметки — только на сервере отеля (ADR-006); на staging раздел «Табель» показывает
выдуманных работников, чтобы его можно было открыть и посмотреть. Люди, табельные номера
и номера терминала придуманы. Графики — пятидневка и «два через два»; каждому работнику —
график с первого числа месяца и номер в терминале. Отметки терминала сюда не входят: их
загрузка файлом — задача #1479, вкладка месяца — #1477 PR 2.

Идемпотентно, как весь сид: у отеля уже есть работники табеля — ничего не делается (заведённых
руками на staging сид не трогает). Флаг раздела `timesheet_enabled` ставит не сид, а
`STAGING_ALL_FEATURES` (`tools/seed._enable_demo_sections`); доступ к разделу — отметка,
её ставит суперадмин в «Сотрудниках».
"""

from __future__ import annotations

import uuid
from datetime import time
from typing import Final

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.config import load_tenant_config
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.logging import get_logger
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


async def seed_demo_timesheet(tenant_id: uuid.UUID) -> None:
    """Работники, графики, назначения и номера терминала демо-отеля (идемпотентно)."""
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
    month_start = utc_now().astimezone(config.tzinfo).date().replace(day=1)
    with tenant_context(tenant_id):
        if await timesheet_api.list_employees():
            logger.info("demo_timesheet_seed_skipped")
            return
        schedules = [
            await timesheet_api.create_schedule(fields, actor_user_id=None)
            for fields in DEMO_SCHEDULES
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
