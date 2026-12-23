"""«Сверка с ручным табелем» по форме отеля (#1597, spec 0096 §8): шапка над заголовком, ФИО
вместо табельного номера, «Итого отработано за месяц» — часы, подзаголовок «дней | часов»,
подитог и подпись не работники; файл одного отдела сверяется с этим отделом.

Образцы выдуманы по устройству настоящих файлов из issue: ФИО и итоги отеля сюда не кладутся.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.modules.timesheet.manual_names import match_names
from hospitality.modules.timesheet.manual_totals import ManualLine, manual_totals
from hospitality.modules.timesheet.tests.conftest import Hotel, TerminalJournal
from hospitality.platform.file_table import TableRow
from hospitality.shared.ports.time_clock import ClockDirection, ClockPunch
from hospitality.shared.tenancy import tenant_context

ZONE = ZoneInfo("Asia/Almaty")
MONDAY = date(2026, 11, 2)
FIVE_DAYS = timesheet_api.ScheduleFields(
    name="Пятидневка 9–18",
    kind=timesheet_api.ScheduleKind.WEEKLY,
    days=(timesheet_api.ShiftSpec(start=time(9), end=time(18)),) * 5 + (None, None),
)


def _table(*rows: list[str]) -> tuple[TableRow, ...]:
    return tuple(TableRow(line, tuple(cells)) for line, cells in enumerate(rows, start=1))


def test_names_match_by_words_initials_and_lookalike_letters() -> None:
    people = [
        ("T1", "Хасенов Ерлан Маратович"),
        ("T2", "Сёмина Анна"),
        ("T3", "Ким Виктор"),
        ("T4", "Ким Виктор"),
        ("T5", "Абаев Данияр Ерланович"),
        ("T6", "Абаев Дастан Ергалиевич"),
    ]
    names = [
        "XАСЕНОВ  ерлан маратович",  # латинская X
        "Семина Анна",
        "Хасенов Е. М.",
        "Ким Виктор",  # тёзки — никому
        "Абаев Д. Е.",  # по первым буквам двое — никому
        "Абаев Данияр Ерланович",
        "Нурланов Асет",
    ]
    assert match_names(names, people) == {
        "XАСЕНОВ  ерлан маратович": "T1",
        "Семина Анна": "T2",
        "Хасенов Е. М.": "T1",
        "Абаев Данияр Ерланович": "T5",
    }


def test_hotel_form_with_title_weekdays_subtotal_and_signature() -> None:
    rows = _table(
        ["Ресторан / Отдел: Бар"],
        ["ТАБЕЛЬ учёта рабочего времени"],
        ["Период: ноябрь 2026"],
        [
            "№",
            "ФИО",
            "Должность",
            "График работы по штатному расписанию",
            "1",
            "2",
            "Итого отработано за месяц",
            "Отработано сверх нормы",
            "Кол-во дней трудового отпуска",
        ],
        ["", "", "", "", "вс", "пн"],
        ["1", "Иванов Иван Иванович", "Бармен", "2/2", "11", "11", "176,5", "0", "0"],
        ["2", "Петрова А. С.", "Бармен", "2/2", "В", "11", "165", "", "14"],
        ["", "Итого", "", "", "", "", "341,5"],
        ["", "Табельщик: Сериков Е."],
    )
    totals = manual_totals(rows)
    assert totals.by_name
    assert totals.lines == {
        "Иванов Иван Иванович": ManualLine(6, None, 176 * 60 + 30),
        "Петрова А. С.": ManualLine(7, None, 165 * 60),
    }


def test_subheader_days_and_hours_under_the_month_total() -> None:
    rows = _table(
        ["№", "ФИО", "1", "2", "Итого отработано за месяц", ""],
        ["", "", "", "", "дней", "часов"],
        ["1", "Иванов Иван", "8", "8", "2", "16"],
    )
    assert manual_totals(rows).lines == {"Иванов Иван": ManualLine(3, 2, 960)}


def _punch(number: str) -> list[ClockPunch]:
    return [
        ClockPunch(
            "entrance",
            number,
            datetime.combine(MONDAY, time(hour), tzinfo=ZONE).astimezone(UTC),
            ClockDirection.UNKNOWN,
        )
        for hour in (9, 18)
    ]


async def _employees(hotel: Hotel, people: list[tuple[str, str, str]]) -> dict[str, uuid.UUID]:
    """Работники «номер, ФИО, отдел»: номер в терминале — он же, пятидневка с прошлой недели."""
    found = {}
    with tenant_context(hotel.tenant_id):
        schedule = await timesheet_api.create_schedule(FIVE_DAYS, actor_user_id=None)
        for number, name, department in people:
            created = await timesheet_api.add_employee(
                timesheet_api.EmployeeCreate(
                    personnel_number=number, full_name=name, department=department
                )
            )
            await timesheet_api.map_clock_id(number, created.id, actor_user_id=hotel.member_id)
            await timesheet_api.assign_schedule(
                timesheet_api.AssignmentCreate(
                    employee_id=created.id,
                    schedule_id=schedule.id,
                    valid_from=MONDAY - timedelta(days=7),
                ),
                actor_user_id=hotel.member_id,
            )
            found[number] = created.id
    return found


async def test_department_form_by_name_against_its_department(
    hotel: Hotel, fake_time_clock: TerminalJournal
) -> None:
    ids = await _employees(
        hotel,
        [
            ("T1", "Иванов Иван Иванович", "Бар"),
            ("T2", "Петрова Анна Сергеевна", "Бар"),
            ("T3", "Хасенов Ерлан", "Кухня"),
            ("T4", "Сидоров Олег", "Бар"),
        ],
    )
    fake_time_clock.publish(hotel.tenant_id, _punch("T1") + _punch("T3") + _punch("T4"))
    await timesheet_api.sync_punches()
    form = (
        "Ресторан / Отдел;Бар\n"
        "ТАБЕЛЬ учёта рабочего времени\n"
        "№;ФИО;Должность;Итого отработано за месяц\n"
        "1;Иванов И. И.;Бармен;8\n"
        "2;Пeтрова Анна Сергеевна;Бармен;0\n"  # латинская «e»
        "3;Ким Виктор;Бармен;8\n"
    )

    with tenant_context(hotel.tenant_id):
        rows = await timesheet_api.reconcile_manual_totals(
            form.encode(), MONDAY, MONDAY + timedelta(days=6)
        )

    assert [
        (
            row.personnel_number,
            row.full_name,
            row.employee_id,
            row.manual_days,
            row.manual_minutes,
            row.minutes,
            row.differs,
        )
        for row in rows
    ] == [
        ("T1", None, ids["T1"], None, 480, 480, False),
        ("T2", None, ids["T2"], None, 0, 0, False),
        # Работал в Баре, а в форме Бара его нет; Кухни (T3) в файле нет вовсе — её не сверяют.
        ("T4", None, ids["T4"], None, None, 480, True),
        (None, "Ким Виктор", None, None, 480, 0, True),
    ]


def test_name_not_found_is_shown_even_with_zero_in_the_file() -> None:
    # «Фамилия Имя | 0» без найденного работника — в таблице расхождений, а не «совпало».
    row = timesheet_api.ManualTotalsRow(
        personnel_number=None,
        full_name="Ким Виктор",
        employee_id=None,
        manual_days=0,
        manual_minutes=None,
        days=0,
        minutes=0,
    )
    assert row.differs
