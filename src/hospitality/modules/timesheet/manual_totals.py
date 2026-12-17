"""«Сверка с ручным табелем» (spec 0096 §8, #1479): итоги вручную против дней табеля за период.

Файл итогов — CSV или XLSX, читает песочница ядра (`platform/file_sandbox.read_table_isolated`,
FOUNDATION §11); файл не хранится. Заголовок — первая из `HEADER_SEARCH_ROWS` строк с колонкой
работника: табельный номер, а нет его — ФИО (форма ручного табеля отеля, #1597; сопоставление —
`manual_names`). Итоги — «дней» и (или) «часов», хотя бы одна из двух; их ищут и в
`SUBHEADER_ROWS` строках под заголовком — подзаголовок «дней | часов» под «Итого отработано за
месяц» точнее надписи над ним. Списки названий ниже; прочие колонки не читаются. Строка без
работника (подитог, подзаголовок, дни недели, подпись) пропускается, повтор заголовка — тоже;
у строки по ФИО — и строка без итогов. Пустые «дней» и «часов» — ноль, колонки нет — не
сравнивается. Часы — «176», «176,5», «176.5» или «176:30»; дней — целое.

По отметкам: дней — дни табеля с отработанными минутами, часов — их сумма (`timesheet_days`,
минуты — календарная доля дня). Строка — на каждого работника файла (по ФИО не найденный — своей
строкой без номера) и на каждого работника с отработанным временем за период, которого в файле
нет, — из подразделений, чьи работники в файле есть: файл одного отдела сверяется с этим отделом.
Причину расхождения выбирает ведущий табель на вкладке «Сверка» (`set_totals_reason`); она
хранится по ключу «период, табельный номер» и возвращается в строке при повторной сверке за тот
же период.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Final

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.timesheet.days import MAX_LIST_DAYS
from hospitality.modules.timesheet.files import file_error
from hospitality.modules.timesheet.manual_names import match_names, name_words
from hospitality.modules.timesheet.models import (
    MAX_FULL_NAME_LENGTH,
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
SUBHEADER_ROWS: Final = 2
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
NAME_HEADERS: Final = frozenset({"фио", "фамилияимяотчество", "фамилияиинициалы"})
DAYS_HEADERS: Final = frozenset(
    {"дней", "дни", "днейявки", "дниявки", "отработанодней", "днейотработано", "days"}
)
# «Итого отработано за месяц» формы отеля — часы: дни в ней всюду названы «дней».
HOURS_HEADERS: Final = frozenset(
    {
        "часов",
        "часы",
        "отработаночасов",
        "часовотработано",
        "итогоотработанозамесяц",
        "итогоотработанозамесяцчасов",
        "hours",
        "workedhours",
    }
)
# Подитог в колонке ФИО — не работник.
TOTAL_NAMES: Final = frozenset({"итого", "всего"})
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


@dataclass(frozen=True)
class ManualLine:
    """Итоги строки файла; `days` или `minutes` None — такой колонки в файле нет."""

    line: int
    days: int | None
    minutes: int | None


@dataclass(frozen=True)
class ManualTotals:
    """Итоги файла по табельному номеру, а без колонки номера (`by_name`) — по ФИО из файла."""

    by_name: bool
    lines: dict[str, ManualLine]


class _Layout:
    def __init__(self, band: Sequence[TableRow]) -> None:
        keys = [_key(cell) for cell in band[0].cells]
        self.line = band[0].line
        self.header = tuple(keys)
        self.number = _find(keys, NUMBER_HEADERS)
        self.name = _find(keys, NAME_HEADERS)
        below_first = [[_key(cell) for cell in row.cells] for row in reversed(band)]
        self.days = next(
            (found for row in below_first if (found := _find(row, DAYS_HEADERS)) is not None), None
        )
        self.hours = next(
            (found for row in below_first if (found := _find(row, HOURS_HEADERS)) is not None), None
        )

    @property
    def complete(self) -> bool:
        has_person = self.number is not None or self.name is not None
        return has_person and (self.days is not None or self.hours is not None)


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
        people = (
            await session.execute(
                select(
                    TimesheetEmployee.personnel_number,
                    TimesheetEmployee.full_name,
                    TimesheetEmployee.id,
                    TimesheetEmployee.department,
                )
            )
        ).all()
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
    employees = {number: (employee_id, department) for number, _, employee_id, department in people}
    in_file, not_found = _by_number(manual, [(number, name) for number, name, _, _ in people])
    departments = {employees[number][1] for number in in_file if number in employees}
    numbers = set(in_file) | {
        number
        for number, (employee_id, department) in employees.items()
        if employee_id in worked and department in departments
    }
    result = []
    for number in sorted(numbers):
        employee_id = employees[number][0] if number in employees else None
        days, minutes = worked.get(employee_id, (0, 0)) if employee_id is not None else (0, 0)
        line = in_file.get(number)
        result.append(
            ManualTotalsRow(
                personnel_number=number,
                employee_id=employee_id,
                manual_days=line.days if line else None,
                manual_minutes=line.minutes if line else None,
                days=int(days),
                minutes=int(minutes),
                reason=reasons.get(number),
            )
        )
    result.extend(
        ManualTotalsRow(
            personnel_number=None,
            full_name=name,
            employee_id=None,
            manual_days=line.days,
            manual_minutes=line.minutes,
            days=0,
            minutes=0,
        )
        for name, line in not_found
    )
    logger.info(
        "timesheet.manual_totals_reconciled",
        rows=len(result),
        differing=sum(row.differs for row in result),
        by_name=manual.by_name,
        not_found=len(not_found),
    )
    return tuple(result)


def _by_number(
    manual: ManualTotals, people: Sequence[tuple[str, str]]
) -> tuple[dict[str, ManualLine], list[tuple[str, ManualLine]]]:
    """Строки файла по табельному номеру и строки по ФИО, работник которых не найден."""
    if not manual.by_name:
        return manual.lines, []
    numbers = match_names(manual.lines, people)
    found: dict[str, ManualLine] = {}
    not_found: list[tuple[str, ManualLine]] = []
    for name, line in manual.lines.items():
        number = numbers.get(name)
        if number is None:
            not_found.append((name, line))
        elif number in found:  # «Иванов Иван Иванович» и «Иванов И. И.» — один работник
            raise file_error(PunchFileProblem.VALUE, line.line)
        else:
            found[number] = line
    return found, not_found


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


def manual_totals(rows: Sequence[TableRow]) -> ManualTotals:
    """Итоги строк файла по табельному номеру или ФИО; не разобрано — AppError с номером строки."""
    layout = None
    for index in range(min(len(rows), HEADER_SEARCH_ROWS)):
        candidate = _Layout(rows[index : index + 1 + SUBHEADER_ROWS])
        if candidate.complete:
            layout = candidate
            break
    if layout is None:
        raise file_error(PunchFileProblem.COLUMNS, None)
    by_name = layout.number is None
    lines: dict[str, ManualLine] = {}
    seen: set[object] = set()
    for row in rows:
        if row.line <= layout.line or tuple(map(_key, row.cells)) == layout.header:
            continue
        person = " ".join(_cell(row, layout.name if by_name else layout.number).split())
        if not person:
            continue
        days_text, hours_text = _cell(row, layout.days), _cell(row, layout.hours)
        if by_name and (_key(person) in TOTAL_NAMES or not (days_text or hours_text)):
            continue
        days = _days(days_text) if layout.days is not None else None
        minutes = _minutes(hours_text) if layout.hours is not None else None
        key = name_words(person) if by_name else person
        limit = MAX_FULL_NAME_LENGTH if by_name else MAX_PERSONNEL_NUMBER_LENGTH
        if (
            key in seen
            or (layout.days is not None and days is None)
            or (layout.hours is not None and minutes is None)
            or len(person) > limit
        ):
            raise file_error(PunchFileProblem.VALUE, row.line)
        seen.add(key)
        lines[person] = ManualLine(row.line, days, minutes)
    return ManualTotals(by_name, lines)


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
