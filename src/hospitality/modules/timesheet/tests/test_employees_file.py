"""«Загрузить список из Excel» (spec 0096 §6–7, §10; #1477): новые добавляются, совпавшие по
табельному номеру обновляются, никто не удаляется; пустое в файле не стирает; повтор файла
ничего не меняет; отказ — без содержимого и без записи; изоляция отелей. Файл — CSV
Fake-адаптера бухгалтерии в порту (`tests/conftest.fake_accounting`).

F811 отключён на файл: фикстура-параметр называется как реимпортированная фикстура.
"""

# ruff: noqa: F811

from __future__ import annotations

from datetime import date

import pytest

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet import employees_file
from hospitality.modules.timesheet.tests.conftest import Hotel
from hospitality.shared.errors import AppError
from hospitality.shared.ports.accounting.timesheet import TimesheetAccounting
from hospitality.shared.tenancy import tenant_context
from tests.conftest import fake_accounting  # noqa: F401  (фикстура для pytest)

HEADER = "personnel_number,full_name,position,department"


def roster(*rows: str) -> bytes:
    """CSV Fake-адаптера: табельный номер, ФИО, должность, подразделение."""
    return "\n".join([HEADER, *rows]).encode()


async def load(hotel: Hotel, data: bytes) -> timesheet_api.EmployeeImport:
    with tenant_context(hotel.tenant_id):
        return await timesheet_api.import_employees(data, actor_user_id=hotel.member_id)


async def cards(hotel: Hotel) -> dict[str, tuple[str, str | None, str | None]]:
    with tenant_context(hotel.tenant_id):
        employees = await timesheet_api.list_employees()
    return {e.personnel_number: (e.full_name, e.position, e.department) for e in employees}


async def test_new_are_added_matched_updated_nobody_removed(
    hotel: Hotel, fake_accounting: TimesheetAccounting
) -> None:
    with tenant_context(hotel.tenant_id):
        kept = await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(
                personnel_number="0007",
                full_name="Только в кабинете",
                hired_on=date(2025, 3, 1),
                dismissed_on=date(2026, 6, 30),
            )
        )
        await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(
                personnel_number="00012", full_name="Старое ФИО", position="Горничная"
            )
        )
        await timesheet_api.add_employee(
            timesheet_api.EmployeeCreate(
                personnel_number="00013", full_name="Без перемен", department="Ресторан"
            )
        )

    result = await load(
        hotel,
        roster(
            "00012,Новое ФИО,Старшая горничная,Хозяйственная служба",
            "00013,Без перемен,,Ресторан",
            "00014,Новенький,Повар,Кухня",
        ),
    )

    assert result == timesheet_api.EmployeeImport(in_file=3, added=1, updated=1, unchanged=1)
    assert await cards(hotel) == {
        "0007": ("Только в кабинете", None, None),
        "00012": ("Новое ФИО", "Старшая горничная", "Хозяйственная служба"),
        "00013": ("Без перемен", None, "Ресторан"),
        "00014": ("Новенький", "Повар", "Кухня"),
    }
    with tenant_context(hotel.tenant_id):
        untouched = await timesheet_api.get_employee(kept.id)
    assert (untouched.hired_on, untouched.dismissed_on) == (date(2025, 3, 1), date(2026, 6, 30))


async def test_empty_cell_does_not_erase_and_repeat_changes_nothing(
    hotel: Hotel, fake_accounting: TimesheetAccounting
) -> None:
    await load(hotel, roster("00012,Айгерим,Горничная,Хозяйственная служба"))

    again = await load(hotel, roster("00012,Айгерим,,"))
    same = await load(hotel, roster("00012,Айгерим,Горничная,Хозяйственная служба"))

    assert again == timesheet_api.EmployeeImport(in_file=1, added=0, updated=0, unchanged=1)
    assert same == again
    assert await cards(hotel) == {"00012": ("Айгерим", "Горничная", "Хозяйственная служба")}


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        (("00012,Айгерим,,", "00012,Данияр,,"), 3),  # табельный номер дважды
        (("00012,Айгерим,,", f"{'9' * 33},Данияр,,"), 3),  # номер длиннее 32 знаков
        (("00012,,Горничная,",), 2),  # номер без ФИО — отказ адаптера
    ],
)
async def test_bad_row_rejects_whole_file_without_content(
    hotel: Hotel,
    fake_accounting: TimesheetAccounting,
    rows: tuple[str, ...],
    line: int,
) -> None:
    with pytest.raises(AppError) as error:
        await load(hotel, roster(*rows))

    assert error.value.code == timesheet_api.ERR_TIMESHEET_FILE_UNREADABLE
    assert error.value.details == [{"problem": "value", "line": line}]
    assert "Данияр" not in error.value.message
    assert await cards(hotel) == {}


async def test_unreadable_file_is_rejected(
    hotel: Hotel, fake_accounting: TimesheetAccounting
) -> None:
    with pytest.raises(AppError) as error:
        await load(hotel, b"\xff\xfe\x00broken")

    assert error.value.details == [{"problem": "format", "line": None}]


async def test_too_many_employees_is_size(
    hotel: Hotel, fake_accounting: TimesheetAccounting, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(employees_file, "MAX_IMPORT_EMPLOYEES", 2)
    with pytest.raises(AppError) as error:
        await load(hotel, roster("1,А,,", "2,Б,,", "3,В,,"))

    assert error.value.details == [{"problem": "size", "line": None}]


async def test_hotels_are_isolated(
    hotel: Hotel, other_hotel: Hotel, fake_accounting: TimesheetAccounting
) -> None:
    await load(other_hotel, roster("00012,Из другого отеля,,"))

    result = await load(hotel, roster("00012,Айгерим,,"))

    assert result.added == 1
    assert await cards(hotel) == {"00012": ("Айгерим", None, None)}
    assert await cards(other_hotel) == {"00012": ("Из другого отеля", None, None)}
