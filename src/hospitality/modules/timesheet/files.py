"""Файл выгрузки программы терминалов (spec 0096 §3, §8; #1479): загрузка отметок и сверка.

- `load_punch_file` — источник отеля файл: отметки выгрузки ложатся в `timesheet_punches` тем же
  путём, что пачка порта (`sync.ingest_punches`), с источником `file`; повторная загрузка того
  же или пересекающегося файла ничего не удваивает — ключ «терминал, номер, время».
- `reconcile_clock_file` — источник терминал: отметки выгрузки против базы за местные дни,
  которые покрывает файл; ничего не пишет. Пара — тот же номер и время ближе минуты (в выгрузке
  бывает без секунд); терминал не сравнивается — ключи программы и наши разные.

Файл разбирает адаптер порта (`read_punch_file`) в песочнице и не хранит: байты живут в памяти
процесса на время запроса. Не разобран — ERR-TIMESHEET-005 с классом причины и номером строки,
без содержимого; отметка старше `PUNCH_FILE_MAX_AGE` или в будущем — `time`, файл шире
`MAX_LIST_DAYS` дней — `size`: пересчёт дней идёт в запросе кабинета и не растягивается на годы.
Права (`keeper`) проверяет вызывающий — кабинет. В логах — id и счётчики.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.timesheet.days import MAX_LIST_DAYS, hotel_config
from hospitality.modules.timesheet.errors import ERR_TIMESHEET_FILE_UNREADABLE
from hospitality.modules.timesheet.models import PunchSource, TimesheetClockId, TimesheetPunch
from hospitality.modules.timesheet.plan import local_midnight
from hospitality.modules.timesheet.schemas import (
    ClockDiscrepancy,
    ClockReconciliation,
    ClockSide,
    PunchFileLoad,
)
from hospitality.modules.timesheet.sync import ingest_punches
from hospitality.platform.config import TenantConfig
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_timesheet_punches_ingested
from hospitality.shared.ports.accounting.core import AccountingFileProblem
from hospitality.shared.ports.time_clock import (
    PUNCH_FILE_BACKEND,
    ClockPunch,
    PunchColumn,
    PunchFileError,
    PunchFileProblem,
    PunchWindow,
    get_time_clock,
    time_clock_or_none,
)
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Отметки ближе этого — одна и та же: выгрузка бывает без секунд.
MATCH_TOLERANCE: Final = timedelta(minutes=1)
# Расхождений в ответе — не больше: файл чужого отеля дал бы десятки тысяч строк экрана.
MAX_LISTED_DISCREPANCIES: Final = 1000


def file_error(
    problem: PunchFileProblem | AccountingFileProblem,
    line: int | None,
    missing: tuple[PunchColumn, ...] = (),
) -> AppError:
    """ERR-TIMESHEET-005: класс причины, номер строки и каких колонок нет — без содержимого
    файла; причина — `PunchFileProblem` порта отметок или `AccountingFileProblem` порта
    бухгалтерии, `missing` — только у выгрузки отметок."""
    names = [column.value for column in missing]
    logger.info(
        "timesheet.file_rejected",
        error_code=ERR_TIMESHEET_FILE_UNREADABLE,
        problem=problem.value,
        line=line,
        missing=names,
    )
    where = "" if line is None else f" at line {line}"
    detail: dict[str, object] = {"problem": problem.value, "line": line}
    if names:
        detail["missing"] = names
    return AppError(
        code=ERR_TIMESHEET_FILE_UNREADABLE,
        message=f"File not parsed: {problem.value}{where}",
        status_code=422,
        details=[detail],
    )


def file_is_source() -> bool:
    """Источник отметок отеля — файл программы подрядчика: «Загрузить отметки» есть, а сверки
    с программой терминалов нет (сверять файл не с чем); иначе — наоборот."""
    port = time_clock_or_none()
    return port is not None and port.backend == PUNCH_FILE_BACKEND


async def load_punch_file(data: bytes, *, actor_user_id: uuid.UUID) -> PunchFileLoad:
    """Отметки выгрузки — в табель отеля; вернуть, сколько их в файле и сколько новых."""
    config = await hotel_config()
    punches = await _read(data, config)
    async with session_scope() as session:
        added = await ingest_punches(session, punches, PunchSource.FILE, config)
    if added:
        record_timesheet_punches_ingested(PunchSource.FILE.value, added)
    logger.info(
        "timesheet.punch_file_loaded",
        in_file=len(punches),
        added=added,
        actor_user_id=str(actor_user_id),
    )
    return PunchFileLoad(in_file=len(punches), added=added)


async def reconcile_clock_file(data: bytes) -> ClockReconciliation:
    """«Сверка с программой терминалов»: отметки выгрузки против базы, без записи."""
    config = await hotel_config()
    punches = await _read(data, config)
    zone = config.tzinfo
    days = {punch.punched_at.astimezone(zone).date() for punch in punches}
    if not days:
        return ClockReconciliation(
            matched=0, program_only=0, ours_only=0, first_day=None, last_day=None, discrepancies=()
        )
    first, last = min(days), max(days)
    async with session_scope() as session:
        stored = await _stored_punches(session, first, last, config)
        employees = await _employees_by_number(session)
    ours: dict[str, list[datetime]] = defaultdict(list)
    for number, moment in stored:
        if moment.astimezone(zone).date() in days:
            ours[number].append(moment)
    program: dict[str, list[datetime]] = defaultdict(list)
    for punch in punches:
        program[punch.clock_user_id].append(punch.punched_at)

    matched = 0
    discrepancies: list[ClockDiscrepancy] = []
    for number in program.keys() | ours.keys():
        pairs, program_only, ours_only = match_times(program.get(number, ()), ours.get(number, ()))
        matched += pairs
        discrepancies.extend(
            ClockDiscrepancy(
                side=side,
                clock_user_id=number,
                punched_at=moment,
                employee_id=employees.get(number),
            )
            for side, moments in (
                (ClockSide.PROGRAM_ONLY, program_only),
                (ClockSide.OURS_ONLY, ours_only),
            )
            for moment in moments
        )
    discrepancies.sort(key=lambda item: (item.punched_at, item.clock_user_id, item.side))
    result = ClockReconciliation(
        matched=matched,
        program_only=sum(item.side is ClockSide.PROGRAM_ONLY for item in discrepancies),
        ours_only=sum(item.side is ClockSide.OURS_ONLY for item in discrepancies),
        first_day=first,
        last_day=last,
        discrepancies=tuple(discrepancies[:MAX_LISTED_DISCREPANCIES]),
    )
    logger.info(
        "timesheet.clock_file_reconciled",
        matched=result.matched,
        program_only=result.program_only,
        ours_only=result.ours_only,
    )
    return result


def match_times(
    program: Iterable[datetime], ours: Iterable[datetime]
) -> tuple[int, list[datetime], list[datetime]]:
    """Пары «программа — мы» одного номера ближе `MATCH_TOLERANCE`, по порядку времени.

    Вернуть число пар и отметки без пары с каждой стороны. Двойная отметка в пределах минуты —
    две отметки: пару получает каждая, пока на другой стороне есть своя.
    """
    left, right = sorted(program), sorted(ours)
    i = j = pairs = 0
    program_only: list[datetime] = []
    ours_only: list[datetime] = []
    while i < len(left) and j < len(right):
        if abs(left[i] - right[j]) < MATCH_TOLERANCE:
            pairs, i, j = pairs + 1, i + 1, j + 1
        elif left[i] < right[j]:
            program_only.append(left[i])
            i += 1
        else:
            ours_only.append(right[j])
            j += 1
    return pairs, program_only + left[i:], ours_only + right[j:]


async def _read(data: bytes, config: TenantConfig) -> Sequence[ClockPunch]:
    """Отметки файла: время — в окне `PunchWindow` от «сейчас», период — не длиннее
    `MAX_LIST_DAYS` местных дней; иначе ERR-TIMESHEET-005 (sec#54)."""
    window = PunchWindow.around(utc_now())
    try:
        punches = await get_time_clock().read_punch_file(
            current_tenant_id(), data, zone=config.tzinfo, window=window
        )
    except PunchFileError as error:
        raise file_error(error.problem, error.line, error.missing) from None
    # Адаптер называет строку; здесь — второй рубеж на случай адаптера, забывшего окно.
    if any(punch.punched_at not in window for punch in punches):
        raise file_error(PunchFileProblem.TIME, None)
    days = {punch.punched_at.astimezone(config.tzinfo).date() for punch in punches}
    if days and (max(days) - min(days)).days >= MAX_LIST_DAYS:
        raise file_error(PunchFileProblem.SIZE, None)
    return punches


async def _stored_punches(
    session: AsyncSession, first: date, last: date, config: TenantConfig
) -> list[tuple[str, datetime]]:
    zone = config.tzinfo
    rows = await session.execute(
        select(TimesheetPunch.clock_user_id, TimesheetPunch.punched_at).where(
            TimesheetPunch.punched_at >= local_midnight(first, zone),
            TimesheetPunch.punched_at < local_midnight(last + timedelta(days=1), zone),
        )
    )
    return [(number, moment) for number, moment in rows]


async def _employees_by_number(session: AsyncSession) -> dict[str, uuid.UUID]:
    rows = await session.execute(
        select(TimesheetClockId.clock_user_id, TimesheetClockId.employee_id).where(
            TimesheetClockId.employee_id.is_not(None)
        )
    )
    return {number: employee_id for number, employee_id in rows if employee_id is not None}
