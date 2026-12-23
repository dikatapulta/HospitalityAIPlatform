"""«Загрузить список из Excel» (spec 0096 §6–7; #1477): работники табеля из выгрузки 1С.

Файл разбирает адаптер порта бухгалтерии (`TimesheetAccounting.read_employees`, ADR-029 §1,
«снимок внутрь») и не хранит: байты живут в памяти процесса на время запроса. Снимок сверяется
с работниками отеля по табельному номеру одной транзакцией:

- номера нет — работник добавляется: ФИО, должность, подразделение;
- номер есть — ФИО обновляется, должность и подразделение — когда в файле они не пусты:
  пустая ячейка или файл без колонки не стирает того, что ведущий табель вписал руками;
- кого нет в файле, тот остаётся как был: никто не удаляется и не увольняется (подсказка
  экрана — запись founder-review PR #1474). Даты приёма и увольнения, связь с учёткой,
  график и номера в терминале загрузка не трогает — дни табеля пересчитывать не нужно.

Повтор того же файла ничего не меняет (ADR-029 §1). Файл не разобран, строка не подходит
(табельный номер длиннее 32 знаков) или табельный номер в файле дважды — ERR-TIMESHEET-005
с классом причины и номером строки, ничего не записано; работников в файле больше
`MAX_IMPORT_EMPLOYEES` — `size`. Права (`keeper`) проверяет вызывающий — кабинет. В логах —
id и счётчики: ФИО и табельные номера — ПД.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Final

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.timesheet.files import file_error
from hospitality.modules.timesheet.models import TimesheetEmployee
from hospitality.modules.timesheet.schemas import EmployeeCreate, EmployeeImport
from hospitality.modules.timesheet.sync import INSERT_CHUNK
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.accounting.core import AccountingFileError, AccountingFileProblem
from hospitality.shared.ports.accounting.timesheet import EmployeeRecord, get_timesheet_accounting
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Работников в одном файле — не больше: у отеля их сотни, десятки тысяч — чужая выгрузка.
MAX_IMPORT_EMPLOYEES: Final = 5000
# Поля карточки, которые загрузка списка сверяет; прочие — только руками в «Изменить».
_SYNCED: Final = ("full_name", "position", "department")


async def import_employees(data: bytes, *, actor_user_id: uuid.UUID) -> EmployeeImport:
    """Список из выгрузки 1С — в работников табеля; вернуть, сколько добавлено и обновлено."""
    try:
        records = await get_timesheet_accounting().read_employees(data)
    except AccountingFileError as error:
        raise file_error(error.problem, error.line) from None
    cards = _cards(records)
    now = utc_now()
    async with session_scope() as session:
        existing = {
            employee.personnel_number: employee
            for employee in await session.scalars(
                select(TimesheetEmployee).where(TimesheetEmployee.personnel_number.in_(list(cards)))
            )
        }
        updated = 0
        for number, card in cards.items():
            employee = existing.get(number)
            if employee is not None and _apply(employee, card):
                updated += 1
        await session.flush()
        new = [card for number, card in cards.items() if number not in existing]
        added = 0
        for start in range(0, len(new), INSERT_CHUNK):
            inserted = await session.scalars(
                insert(TimesheetEmployee)
                .values(
                    [
                        {
                            "id": uuid.uuid4(),
                            "tenant_id": current_tenant_id(),
                            "created_at": now,
                            "updated_at": now,
                            # Строки одной вставки — с одинаковыми ключами: пустое — NULL.
                            **card.model_dump(include={"personnel_number", *_SYNCED}),
                        }
                        for card in new[start : start + INSERT_CHUNK]
                    ]
                )
                # Номер, заведённый параллельно другой загрузкой, — уже не новый.
                .on_conflict_do_nothing(index_elements=["tenant_id", "personnel_number"])
                .returning(TimesheetEmployee.id)
            )
            added += len(inserted.all())
    result = EmployeeImport(
        in_file=len(cards), added=added, updated=updated, unchanged=len(cards) - added - updated
    )
    logger.info(
        "timesheet.employees_imported",
        in_file=result.in_file,
        added=result.added,
        updated=result.updated,
        actor_user_id=str(actor_user_id),
    )
    return result


def _cards(records: Sequence[EmployeeRecord]) -> dict[str, EmployeeCreate]:
    """Карточки по табельному номеру в порядке файла; строка не подходит — ERR-TIMESHEET-005."""
    if len(records) > MAX_IMPORT_EMPLOYEES:
        raise file_error(AccountingFileProblem.SIZE, None)
    cards: dict[str, EmployeeCreate] = {}
    for record in records:
        fields: dict[str, str] = {
            "personnel_number": record.personnel_number,
            "full_name": record.full_name,
        }
        if record.position:
            fields["position"] = record.position
        if record.department:
            fields["department"] = record.department
        try:
            card = EmployeeCreate.model_validate(fields)
        except ValidationError:
            raise file_error(AccountingFileProblem.VALUE, record.line) from None
        if card.personnel_number in cards:
            raise file_error(AccountingFileProblem.VALUE, record.line)
        cards[card.personnel_number] = card
    return cards


def _apply(employee: TimesheetEmployee, card: EmployeeCreate) -> bool:
    """Поля из файла — в карточку; пустое в файле не стирает. Вернуть, изменилось ли что-то."""
    changed = False
    for field in _SYNCED:
        if field not in card.model_fields_set:
            continue
        value = getattr(card, field)
        if getattr(employee, field) != value:
            setattr(employee, field, value)
            changed = True
    return changed
