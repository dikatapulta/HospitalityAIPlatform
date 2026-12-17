"""Отметки из таблицы выгрузки программы терминалов (spec 0096 §3, ADR-028 §3).

Образца выгрузки подрядчика нет — слово основателя 17.12 в #1479: «сам придумай», поэтому
колонки ищутся по заголовку, а не по месту: номер в терминале, время (одной колонкой или датой
и временем порознь), терминал и направление — по спискам названий ниже. Английские — из
публичных описаний программ ZKTeco: ZKBioTime («Employee ID», «Punch Time», «Punch State»,
поля API `emp_code`, `punch_time`, `terminal_sn`), ZKTime 5.0 и ZKTime.Net («AC-No.», «No.»,
«Date/Time», «Location ID», «Status»); русские — их переводы, проверяются на первом настоящем
файле (шаг приёмки — `docs/runbooks/timesheet.md`). Строка заголовка — первая из
`HEADER_SEARCH_ROWS`, где нашлись номер и время: строки названия отчёта над ней пропускаются,
повтор заголовка на каждой странице — тоже. Новое название встаёт в список строкой.

Заголовка нет нигде — файл может быть `attlog.dat` с флешки терминала: строки через табуляцию
без заголовка, «номер, время ГГГГ-ММ-ДД ЧЧ:ММ:СС, коды». Узнаётся только по первой непустой
строке ровно такого вида; коды после времени не читаются: какой из них направление, описания
расходятся, и флаг «приход/уход» у моделей ненадёжен — направление `unknown`. Иначе — отказ
`columns` с теми колонками, которых не нашлось в самой полной строке-кандидате: молча
угадывать колонку по содержимому разбор не берётся.

Отчёт ZKBioTime «First & Last» (#1597, настоящий файл отеля) — строка на работника за день:
дата, первая и последняя отметка дня («First Punch», «Last Punch»), а колонки времени отметки
нет. Из строки — две отметки с направлением `unknown`: у ночной смены первая отметка дня —
уход прошлой смены, последняя — приход новой. Первая равна последней — отметка одна (день ждёт
решения), обе пусты — у строки отметок нет. Отметки между первой и последней отчёт теряет.

Колонки с именами, отделом, способом проверки и фото не читаются: их названий в списках нет,
и значение такой колонки не попадает ни в отметку, ни в ошибку.

- Строка без номера — событие без человека (тревога двери, кнопка выхода): пропускается.
- Время без пояса — местное время отеля `zone`; форматы — ISO 8601, «01.12.2026 09:00[:00]»,
  «2026/12/01 09:00». «12/01/2026» не принимается: день и месяц в нём не различить. Непустая
  ячейка времени, которая не разобралась («25:00»), — отказ, а не полночь из ячейки даты;
  время вне окна `PunchWindow` вызывающего (опечатка в годе) — тоже отказ `time`.
- Терминала в файле нет (и у `attlog.dat`) — `file`; длиннее 32 знаков — первые 32.
- Направление — «Check In» / «Вход» и подобные — `in`, «Check Out» / «Выход» — `out`,
  прочее и пусто — `unknown`: день считается по первой и последней отметке (spec 0096 §9).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, tzinfo
from typing import Final

from hospitality.platform.file_table import TableRow
from hospitality.shared.ports.time_clock import (
    MAX_TERMINAL_KEY_LENGTH,
    ClockDirection,
    ClockPunch,
    PunchColumn,
    PunchFileError,
    PunchFileProblem,
    PunchWindow,
)

HEADER_SEARCH_ROWS: Final = 20
DEFAULT_TERMINAL: Final = "file"

# Названия колонок после `_normalize` (регистр, «ё», «_» и хвостовые «.:#№» не важны). Порядок —
# приоритет: первое найденное побеждает, поэтому общие «id», «no» и «номер» — последними.
# Не брать: «userid» базы ZKTime (внутренний ключ, не номер в терминале), «ID Number» (номер
# удостоверения), «Табельный номер» (номер 1С, а не терминала) — молча дали бы чужой номер.
NUMBER_HEADERS: Final = (
    "user id",
    "employee id",
    "emp id",
    "emp code",
    "employee code",
    "employee no",
    "personnel id",
    "person id",
    "enroll id",
    "enroll no",
    "enrollnumber",
    "ac-no",
    "ac no",
    "pin",
    "номер в терминале",
    "id сотрудника",
    "id пользователя",
    "id персонала",
    "код сотрудника",
    "номер сотрудника",
    "номер пользователя",
    "персональный номер",
    "пин",
    "id",
    "no",
    "номер",
)
DATETIME_HEADERS: Final = (
    "punch time",
    "check time",
    "event time",
    "verify time",
    "attendance time",
    "clock time",
    "date time",
    "datetime",
    "date and time",
    "date/time",
    "date & time",
    "время отметки",
    "время события",
    "время регистрации",
    "дата и время",
    "дата/время",
    "дата время",
    "time",
    "время",
)
DATE_HEADERS: Final = ("punch date", "att date", "date", "дата")
# Отчёт «First & Last»: английские — из файла отеля (#1597), русские — их переводы.
FIRST_PUNCH_HEADERS: Final = ("first punch", "первая отметка")
LAST_PUNCH_HEADERS: Final = ("last punch", "последняя отметка")
TERMINAL_HEADERS: Final = (
    "device name",
    "device alias",
    "terminal alias",
    "terminal name",
    "device",
    "terminal",
    "device sn",
    "terminal sn",
    "serial number",
    "sn",
    "reader name",
    "event point",
    "location id",
    "machine no",
    "имя устройства",
    "название устройства",
    "имя терминала",
    "устройство",
    "терминал",
    "серийный номер",
    "точка события",
    "номер устройства",
)
DIRECTION_HEADERS: Final = (
    "punch state",
    "att state",
    "check type",
    "in/out",
    "in/out mode",
    "inoutmode",
    "direction",
    "state",
    "status",
    "тип отметки",
    "статус отметки",
    "состояние отметки",
    "направление",
    "вход/выход",
    "состояние",
    "статус",
)

_IN: Final = frozenset({"checkin", "in", "cin", "otin", "overtimein", "breakin", "вход", "приход"})
_OUT: Final = frozenset(
    {"checkout", "out", "cout", "otout", "overtimeout", "breakout", "выход", "уход"}
)
_DATE_FORMATS: Final = ("%d.%m.%Y", "%Y/%m/%d", "%d.%m.%y")
_TIME_FORMATS: Final = ("%H:%M:%S", "%H:%M")
_LETTERS = re.compile(r"[^a-zа-я]")
# Строка `attlog.dat`: номер, время «ГГГГ-ММ-ДД ЧЧ:ММ:СС», дальше только числовые коды.
_ATTLOG_NUMBER = re.compile(r"[0-9A-Za-z]{1,24}")
_ATTLOG_MOMENT = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_ATTLOG_CODE = re.compile(r"\d{0,9}")


def _normalize(cell: str) -> str:
    text = " ".join(cell.lower().replace("ё", "е").replace("_", " ").split())
    return text.strip(" .:#№")


def _find(headers: Sequence[str], names: Sequence[str]) -> int | None:
    for name in names:
        if name in headers:
            return headers.index(name)
    return None


class _Layout:
    """Где в строке какая колонка; `date` — None, когда время одной колонкой; `clocks` —
    колонки времени отметок строки: одна, у «First & Last» — первая и последняя за день."""

    def __init__(self, row: TableRow) -> None:
        self.header = tuple(_normalize(cell) for cell in row.cells)
        self.line = row.line
        self.number = _find(self.header, NUMBER_HEADERS)
        self.date = _find(self.header, DATE_HEADERS)
        self.terminal = _find(self.header, TERMINAL_HEADERS)
        self.direction = _find(self.header, DIRECTION_HEADERS)
        moment = _find(self.header, DATETIME_HEADERS)
        first = _find(self.header, FIRST_PUNCH_HEADERS)
        last = _find(self.header, LAST_PUNCH_HEADERS)
        self.day_report = moment is None and (first is not None or last is not None)
        self.clocks: tuple[int | None, ...] = (first, last) if self.day_report else (moment,)

    @classmethod
    def attlog(cls) -> _Layout:
        """`attlog.dat` без заголовка: номер — первая ячейка, время — вторая."""
        return cls(TableRow(0, ("user id", "punch time")))

    @property
    def missing(self) -> tuple[PunchColumn, ...]:
        found = {
            PunchColumn.NUMBER: self.number is not None,
            PunchColumn.TIME: self.date is not None or any(i is not None for i in self.clocks),
        }
        return tuple(column for column, present in found.items() if not present)

    @property
    def complete(self) -> bool:
        return not self.missing


def punches_from_table(
    rows: Sequence[TableRow], zone: tzinfo, window: PunchWindow | None = None
) -> tuple[ClockPunch, ...]:
    """Отметки из строк таблицы; не разобрано или время вне `window` — `PunchFileError`
    с номером строки файла; колонок нет — `columns` с тем, каких не хватает."""
    layout = _header_layout(rows)
    punches: list[ClockPunch] = []
    for row in rows:
        if row.line <= layout.line or tuple(map(_normalize, row.cells)) == layout.header:
            continue
        for punch in _punches(row, layout, zone):
            if window is not None and punch.punched_at not in window:
                raise PunchFileError(PunchFileProblem.TIME, line=row.line)
            punches.append(punch)
    return tuple(punches)


def _header_layout(rows: Sequence[TableRow]) -> _Layout:
    candidates = [_Layout(row) for row in rows[:HEADER_SEARCH_ROWS]]
    for candidate in candidates:
        if candidate.complete:
            return candidate
    if rows and _is_attlog_row(rows[0]):
        return _Layout.attlog()
    # Самая полная строка-кандидат называет, чего не хватает; ничьей — первая из равных.
    fullest = min(candidates, key=lambda candidate: len(candidate.missing), default=None)
    missing = fullest.missing if fullest is not None else tuple(PunchColumn)
    raise PunchFileError(PunchFileProblem.COLUMNS, missing=missing)


def _is_attlog_row(row: TableRow) -> bool:
    cells = [cell.strip() for cell in row.cells]
    return (
        len(cells) >= 2
        and _ATTLOG_NUMBER.fullmatch(cells[0]) is not None
        and _ATTLOG_MOMENT.fullmatch(cells[1]) is not None
        and all(_ATTLOG_CODE.fullmatch(cell) for cell in cells[2:])
    )


def _cell(row: TableRow, index: int | None) -> str:
    if index is None or index >= len(row.cells):
        return ""
    return row.cells[index].strip()


def _punches(row: TableRow, layout: _Layout, zone: tzinfo) -> tuple[ClockPunch, ...]:
    number = _cell(row, layout.number)
    if not number:
        return ()
    day = _cell(row, layout.date)
    clocks = [_cell(row, index) for index in layout.clocks]
    if layout.day_report:  # пустая ячейка — отметки нет, а не полночь из ячейки даты
        clocks = [clock for clock in clocks if clock]
    moments: list[datetime] = []
    for clock in clocks:
        moment = _moment(day, clock, zone)
        if moment is None:
            raise PunchFileError(PunchFileProblem.TIME, line=row.line)
        if moment not in moments:  # первая равна последней — одна отметка
            moments.append(moment)
    terminal = " ".join(_cell(row, layout.terminal).split())[:MAX_TERMINAL_KEY_LENGTH].strip()
    direction = _direction(_cell(row, layout.direction))
    try:
        return tuple(
            ClockPunch(
                terminal_key=terminal or DEFAULT_TERMINAL,
                clock_user_id=number,
                punched_at=moment,
                direction=direction,
            )
            for moment in moments
        )
    except ValueError:  # номер длиннее 24 знаков или с управляющими символами
        raise PunchFileError(PunchFileProblem.VALUE, line=row.line) from None


def _moment(day: str, clock: str, zone: tzinfo) -> datetime | None:
    """Момент отметки в UTC из даты и времени порознь или одной колонки; не разобран — None."""
    whole = _datetime(clock) if clock else None
    if whole is None and day:
        parsed_clock = _time(clock) if clock else None
        day_whole = _datetime(day)
        if parsed_clock is None:
            if clock:  # время есть, но не разобрано — отказ, а не полночь из ячейки даты
                return None
            whole = day_whole
        else:
            # Ячейка даты в XLSX бывает форматом «дата и время» (полночь): из неё — только дата.
            parsed_day = day_whole.date() if day_whole is not None else _date(day)
            if parsed_day is None:
                return None
            whole = datetime.combine(parsed_day, parsed_clock)
    if whole is None:
        return None
    if whole.tzinfo is None:
        whole = whole.replace(tzinfo=zone)
    return whole.astimezone(UTC)


def _datetime(text: str) -> datetime | None:
    """Дата со временем; одна дата или одно время — None (время у даты обязано быть)."""
    if ":" not in text or not any(char in text for char in "-./"):
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for day_format in _DATE_FORMATS:
        for time_format in _TIME_FORMATS:
            try:
                return datetime.strptime(text, f"{day_format} {time_format}")  # noqa: DTZ007 — местное, пояс ставит вызывающий
            except ValueError:
                continue
    return None


def _date(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    for day_format in _DATE_FORMATS:
        try:
            return datetime.strptime(text, day_format).date()  # noqa: DTZ007 — только дата
        except ValueError:
            continue
    return None


def _time(text: str) -> time | None:
    for time_format in _TIME_FORMATS:
        try:
            return datetime.strptime(text, time_format).time()  # noqa: DTZ007 — только время
        except ValueError:
            continue
    return None


def _direction(text: str) -> ClockDirection:
    key = _LETTERS.sub("", text.lower().replace("ё", "е"))
    if key in _IN:
        return ClockDirection.IN
    if key in _OUT:
        return ClockDirection.OUT
    return ClockDirection.UNKNOWN
