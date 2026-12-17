"""«Сверка с ручным табелем» (spec 0096 §8, #1479): итоги вручную против дней табеля за период.

Файл итогов — CSV или XLSX, читает песочница ядра (`platform/file_sandbox.read_table_isolated`,
FOUNDATION §11); файл не хранится. Колонки ищутся по заголовку в первых `HEADER_SEARCH_ROWS`
строках: табельный номер, дней, часов — списки названий ниже; ФИО и прочие колонки не читаются.
Строка без табельного номера (подитог, подпись) пропускается, повтор заголовка — тоже; пустые
«дней» и «часов» — ноль. Часы — «176», «176,5», «176.5» или «176:30»; дней — целое.

По отметкам: дней — дни табеля с отработанными минутами, часов — их сумма (`timesheet_days`,
минуты — календарная доля дня). Строка — на каждый табельный номер файла и на каждого работника
с отработанным временем за период, которого в файле нет. Причину расхождения выбирает ведущий
табель на вкладке «Сверка» (`set_totals_reason`); она хранится по ключу «период, табельный
номер» и возвращается в строке при повторной сверке за тот же период.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Final

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.timesheet.days import MAX_LIST_DAYS
from hospitality.modules.timesheet.files import file_error
from hospitality.modules.timesheet.models import (
    MAX_PERSONNEL_NUMBER_LENGTH,
    TimesheetDay,
    TimesheetEmployee,
    TimesheetTotalsReason,
)
from hospitality.modules.timesheet.schemas import ManualTotalsRow, TotalsReasonWrite
from hospitality.platform.file_sandbox import read_table_isolated
from hospitality.platform.file_table import TableError, TableProblem, TableRow
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.time_clock import PunchFileProblem
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

HEADER_SEARCH_ROWS: Final = 20
# Названия колонок после `_key`: только буквы, нижний регистр, «ё» — «е».
NUMBER_HEADERS: Final = frozenset(
    {
        "табельныйномер",
        "табномер",
        "таб",
        "табельный",
        "номертабельный",
        "personnelnumber",
        "employeenumber",
    }
)
DAYS_HEADERS: Final = frozenset(
    {"дней", "дни", "днейявки", "дниявки", "отработанодней", "днейотработано", "days"}
)
HOURS_HEADERS: Final = frozenset(
    {"часов", "часы", "отработаночасов", "часовотработано", "hours", "workedhours"}
)
MAX_MANUAL_DAYS: Final = 366
MAX_MANUAL_HOURS: Final = 24 * 366

_NOT_LETTERS = re.compile(r"[^a-zа-я]")
_HOURS_MINUTES = re.compile(r"(\d{1,5}):([0-5]\d)", re.ASCII)
_PROBLEMS: Final = {
    TableProblem.FORMAT: PunchFileProblem.FORMAT,
    TableProblem.SIZE: PunchFileProblem.SIZE,
}


def _key(cell: str) -> str:
    return _NOT_LETTERS.sub("", cell.lower().replace("ё", "е"))


class _Layout:
    def __init__(self, row: TableRow) -> None:
        keys = [_key(cell) for cell in row.cells]
        self.line = row.line
        self.header = tuple(keys)
        self.number = _find(keys, NUMBER_HEADERS)
        self.days = _find(keys, DAYS_HEADERS)
        self.hours = _find(keys, HOURS_HEADERS)

    @property
    def complete(self) -> bool:
        return None not in (self.number, self.days, self.hours)


def _find(keys: Sequence[str], names: frozenset[str]) -> int | None:
    return next((index for index, key in enumerate(keys) if key in names), None)


def _check_period(date_from: date, date_to: date) -> None:
    if date_to < date_from or (date_to - date_from).days >= MAX_LIST_DAYS:
        raise ValueError(f"period is 1..{MAX_LIST_DAYS} days")


async def reconcile_manual_totals(
    data: bytes, date_from: date, date_to: date
) -> tuple[ManualTotalsRow, ...]:
    """Итоги ручного табеля за период против дней табеля; не разобран — ERR-TIMESHEET-005."""
    _check_period(date_from, date_to)
    try:
        rows = await read_table_isolated(data)
    except TableError as error:
        raise file_error(_PROBLEMS[error.problem], error.line) from None
    manual = manual_totals(rows)
    async with session_scope() as session:
        employees = {
            number: employee_id
            for number, employee_id in await session.execute(
                select(TimesheetEmployee.personnel_number, TimesheetEmployee.id)
            )
        }
        worked = {
            employee_id: (days, minutes)
            for employee_id, days, minutes in await session.execute(
                select(
                    TimesheetDay.employee_id,
                    func.count(),
                    func.sum(TimesheetDay.worked_minutes),
                )
                .where(
                    TimesheetDay.work_date.between(date_from, date_to),
                    TimesheetDay.worked_minutes > 0,
                )
                .group_by(TimesheetDay.employee_id)
            )
        }
        reasons = {
            number: reason
            for number, reason in await session.execute(
                select(TimesheetTotalsReason.personnel_number, TimesheetTotalsReason.reason).where(
                    TimesheetTotalsReason.date_from == date_from,
                    TimesheetTotalsReason.date_to == date_to,
                )
            )
        }
    numbers = set(manual) | {
        number for number, employee_id in employees.items() if employee_id in worked
    }
    result = []
    for number in sorted(numbers):
        employee_id = employees.get(number)
        days, minutes = worked.get(employee_id, (0, 0)) if employee_id is not None else (0, 0)
        manual_days, manual_minutes = manual.get(number, (None, None))
        result.append(
            ManualTotalsRow(
                personnel_number=number,
                employee_id=employee_id,
                manual_days=manual_days,
                manual_minutes=manual_minutes,
                days=int(days),
                minutes=int(minutes),
                reason=reasons.get(number),
            )
        )
    logger.info(
        "timesheet.manual_totals_reconciled",
        rows=len(result),
        differing=sum(row.differs for row in result),
    )
    return tuple(result)


async def set_totals_reason(choice: TotalsReasonWrite, *, actor_user_id: uuid.UUID) -> None:
    """Причина расхождения за период по табельному номеру; `reason` None — снять выбор.

    Повтор того же выбора ничего не ломает (P-8): строка одна на «период, номер».
    """
    _check_period(choice.date_from, choice.date_to)
    key = (
        TimesheetTotalsReason.date_from == choice.date_from,
        TimesheetTotalsReason.date_to == choice.date_to,
        TimesheetTotalsReason.personnel_number == choice.personnel_number,
    )
    async with session_scope() as session:
        if choice.reason is None:
            await session.execute(delete(TimesheetTotalsReason).where(*key))
        else:
            statement = insert(TimesheetTotalsReason).values(
                id=uuid.uuid4(),
                tenant_id=current_tenant_id(),
                date_from=choice.date_from,
                date_to=choice.date_to,
                personnel_number=choice.personnel_number,
                reason=choice.reason,
                decided_by_id=actor_user_id,
                decided_at=utc_now(),
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=["tenant_id", "date_from", "date_to", "personnel_number"],
                    set_={
                        name: statement.excluded[name]
                        for name in ("reason", "decided_by_id", "decided_at")
                    },
                )
            )
    logger.info(
        "timesheet.totals_reason_set",
        reason=choice.reason.value if choice.reason is not None else None,
        actor_user_id=str(actor_user_id),
    )


def manual_totals(rows: Sequence[TableRow]) -> dict[str, tuple[int, int]]:
    """Табельный номер → (дней, минут) из строк файла; не разобрано — AppError с номером строки."""
    layout = next(
        (
            candidate
            for candidate in (_Layout(row) for row in rows[:HEADER_SEARCH_ROWS])
            if candidate.complete
        ),
        None,
    )
    if layout is None:
        raise file_error(PunchFileProblem.COLUMNS, None)
    totals: dict[str, tuple[int, int]] = {}
    for row in rows:
        if row.line <= layout.line or tuple(map(_key, row.cells)) == layout.header:
            continue
        number = _cell(row, layout.number)
        if not number:
            continue
        days = _days(_cell(row, layout.days))
        minutes = _minutes(_cell(row, layout.hours))
        if (
            number in totals
            or days is None
            or minutes is None
            or len(number) > MAX_PERSONNEL_NUMBER_LENGTH
        ):
            raise file_error(PunchFileProblem.VALUE, row.line)
        totals[number] = (days, minutes)
    return totals


def _cell(row: TableRow, index: int | None) -> str:
    if index is None or index >= len(row.cells):
        return ""
    return row.cells[index].strip()


def _days(text: str) -> int | None:
    value = _decimal(text)
    if value is None or value != value.to_integral_value() or not 0 <= value <= MAX_MANUAL_DAYS:
        return None
    return int(value)


def _minutes(text: str) -> int | None:
    """Часы — минутами, округление до минуты (spec 0096 §9)."""
    if ":" in text:
        match = _HOURS_MINUTES.fullmatch(text)
        if match is None:
            return None
        total = int(match.group(1)) * 60 + int(match.group(2))
        return total if total <= MAX_MANUAL_HOURS * 60 else None
    value = _decimal(text)
    if value is None or not 0 <= value <= MAX_MANUAL_HOURS:
        return None
    return int((value * 60).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _decimal(text: str) -> Decimal | None:
    if not text:
        return Decimal(0)
    try:
        value = Decimal(text.replace(" ", "").replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None
