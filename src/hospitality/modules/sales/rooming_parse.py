"""Список гостей группы без базы (spec 0098 §6): колонки шаблона, строки, замечания, число
номеров, отпечаток и «Что изменилось» между версиями.

Таблицу файла читает песочница ядра (`platform/file_sandbox.read_table_isolated`); здесь — что
значат её ячейки. Заголовок — первая из `HEADER_SEARCH_ROWS` строк с колонкой фамилии (или ФИО);
читаются только колонки шаблона по названиям ниже, прочие — нет: паспортов и дат рождения
в модуле не бывает. Пустые заезд и выезд — даты группы. Дата — «2026-12-01» (ячейка-дата
XLSX), «01.12.2026», «1.12.26» или «01/12/2026»; не разобрана — замечание и дата группы.

Сопоставление версий — по фамилии и имени без регистра и лишних пробелов; однофамильцы-тёзки
сопоставляются по порядку. Пара с другими датами или типом — «сменили даты или тип»; убранный
и добавленный с теми же типом и датами — «заменён» (один вместо другого в том же номере);
остальные — «добавлен» и «убран».
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Final, Literal, Protocol

from hospitality.modules.sales.group_schemas import (
    MAX_ROOMING_ROWS,
    RoomingRemark,
    RoomingRemarkCode,
)
from hospitality.platform.file_table import TableRow

HEADER_SEARCH_ROWS: Final = 20

type Field = Literal[
    "last_name", "first_name", "full_name", "room_type", "check_in", "check_out", "roommate", "note"
]

# Названия колонок после `_key`: только буквы и цифры, нижний регистр, «ё» — «е». Шаблон
# отеля — первые названия; остальные — как пишут клиенты (spec 0098 §6).
HEADERS: Final[dict[Field, frozenset[str]]] = {
    "last_name": frozenset({"фамилия", "lastname", "surname", "familyname"}),
    "first_name": frozenset({"имя", "firstname", "givenname"}),
    "full_name": frozenset({"фио", "фамилияимя", "гость", "guest", "guestname", "fullname"}),
    "room_type": frozenset(
        {"типномера", "категория", "категорияномера", "тип", "roomtype", "room", "номер"}
    ),
    "check_in": frozenset({"заезд", "датазаезда", "arrival", "arrivaldate", "checkin"}),
    "check_out": frozenset({"выезд", "датавыезда", "departure", "departuredate", "checkout"}),
    "roommate": frozenset({"соседпономеру", "сосед", "соседи", "sharewith", "roommate", "sharer"}),
    "note": frozenset(
        {"примечание", "примечания", "комментарий", "note", "notes", "comment", "comments"}
    ),
}
# Колонки шаблона в порядке «Скачать шаблон» — его надписи.
TEMPLATE_HEADERS: Final = (
    "Фамилия",
    "Имя",
    "Тип номера",
    "Заезд",
    "Выезд",
    "Сосед по номеру",
    "Примечание",
)

_KEY_NOISE: Final = re.compile(r"[^0-9a-zа-я]")
_ISO_DATE: Final = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:T[\d:]+)?$")
_DOTTED_DATE: Final = re.compile(r"^(\d{1,2})[./](\d{1,2})[./](\d{2}|\d{4})$")


class RoomingFileError(ValueError):
    """Файл не похож на список гостей: нет колонки фамилии, нет строк, строк слишком много."""


@dataclass(frozen=True, slots=True)
class ParsedRow:
    line: int
    last_name: str
    first_name: str | None
    room_type: str | None
    check_in: date | None
    check_out: date | None
    roommate: str | None
    note: str | None


@dataclass(frozen=True, slots=True)
class ParsedList:
    rows: tuple[ParsedRow, ...]
    remarks: tuple[RoomingRemark, ...]
    rooms_count: int
    content_hash: str


class RowLike(Protocol):
    """Строка версии из базы или разобранная из файла: сравнение версий читает только эти поля."""

    @property
    def last_name(self) -> str: ...
    @property
    def first_name(self) -> str | None: ...
    @property
    def room_type(self) -> str | None: ...
    @property
    def check_in(self) -> date | None: ...
    @property
    def check_out(self) -> date | None: ...


def _key(value: str) -> str:
    return _KEY_NOISE.sub("", value.lower().replace("ё", "е"))


def _clean(value: str) -> str | None:
    text = " ".join(value.split())
    return text or None


def name_key(row: RowLike) -> str:
    """Гость без регистра и лишних пробелов: «фамилия имя»."""
    return " ".join(f"{row.last_name} {row.first_name or ''}".lower().replace("ё", "е").split())


def _columns(cells: Sequence[str]) -> dict[Field, int]:
    found: dict[Field, int] = {}
    for index, cell in enumerate(cells):
        key = _key(cell)
        for name, titles in HEADERS.items():
            if key in titles and name not in found:
                found[name] = index
    return found


def _parse_date(value: str) -> date | None:
    """Дата ячейки; не дата — ValueError."""
    if match := _ISO_DATE.match(value):
        return date(int(match[1]), int(match[2]), int(match[3]))
    if match := _DOTTED_DATE.match(value):
        year = int(match[3])
        return date(year + 2000 if year < 100 else year, int(match[2]), int(match[1]))
    raise ValueError(value)


def parse_rooming(
    table: Sequence[TableRow],
    *,
    group_check_in: date | None,
    group_check_out: date | None,
    rooms_planned: int | None,
) -> ParsedList:
    """Строки и замечания списка; не список гостей — `RoomingFileError`."""
    header_at, columns = next(
        (
            (position, found)
            for position, row in enumerate(table[:HEADER_SEARCH_ROWS])
            if ("last_name" in (found := _columns(row.cells)) or "full_name" in found)
        ),
        (None, {}),
    )
    if header_at is None:
        raise RoomingFileError("no last name column")
    header = tuple(_key(cell) for cell in table[header_at].cells)
    rows: list[ParsedRow] = []
    remarks: list[RoomingRemark] = []
    for source in table[header_at + 1 :]:
        if tuple(_key(cell) for cell in source.cells) == header:
            continue  # заголовок повторён на втором листе печати
        cells = {name: _cell(source.cells, index) for name, index in columns.items()}
        if not any(cells.values()):
            continue
        rows.append(_row(source.line, cells, group_check_in, group_check_out, remarks))
        if len(rows) > MAX_ROOMING_ROWS:
            raise RoomingFileError("too many rows")
    if not rows:
        raise RoomingFileError("no guests")
    remarks.extend(_duplicates(rows))
    rooms = rooms_needed(rows)
    if rooms_planned is not None and rooms > rooms_planned:
        remarks.append(RoomingRemark(code=RoomingRemarkCode.TOO_MANY_ROOMS))
    return ParsedList(tuple(rows), tuple(remarks), rooms, content_hash(rows))


def _cell(cells: Sequence[str], index: int) -> str | None:
    return _clean(cells[index]) if index < len(cells) else None


def _row(
    line: int,
    cells: dict[Field, str | None],
    group_in: date | None,
    group_out: date | None,
    remarks: list[RoomingRemark],
) -> ParsedRow:
    last_name, first_name = cells.get("last_name"), cells.get("first_name")
    if last_name is None and (full := cells.get("full_name")):
        last_name, _, rest = full.partition(" ")
        first_name = first_name or _clean(rest)
    if not last_name:
        remarks.append(RoomingRemark(code=RoomingRemarkCode.EMPTY_LAST_NAME, line=line))
    dates: list[date | None] = []
    for raw, default in ((cells.get("check_in"), group_in), (cells.get("check_out"), group_out)):
        try:
            dates.append(_parse_date(raw) if raw else default)
        except ValueError:
            remarks.append(RoomingRemark(code=RoomingRemarkCode.BAD_DATE, line=line))
            dates.append(default)
    check_in, check_out = dates
    if _outside(check_in, check_out, group_in, group_out):
        remarks.append(RoomingRemark(code=RoomingRemarkCode.DATES_OUTSIDE, line=line))
    return ParsedRow(
        line=line,
        last_name=last_name or "",
        first_name=first_name,
        room_type=cells.get("room_type"),
        check_in=check_in,
        check_out=check_out,
        roommate=cells.get("roommate"),
        note=cells.get("note"),
    )


def _outside(
    check_in: date | None, check_out: date | None, group_in: date | None, group_out: date | None
) -> bool:
    if check_in is not None and check_out is not None and check_out <= check_in:
        return True
    early = check_in is not None and group_in is not None and check_in < group_in
    late = check_out is not None and group_out is not None and check_out > group_out
    return early or late


def _duplicates(rows: Sequence[ParsedRow]) -> Iterable[RoomingRemark]:
    seen: set[str] = set()
    for row in rows:
        key = name_key(row)
        if row.last_name and key in seen:
            yield RoomingRemark(code=RoomingRemarkCode.DUPLICATE, line=row.line)
        seen.add(key)


class GuestNames(Protocol):
    """Строка списка из базы или из файла: имя гостя и сосед по номеру."""

    @property
    def last_name(self) -> str: ...
    @property
    def first_name(self) -> str | None: ...
    @property
    def roommate(self) -> str | None: ...


def rooms_needed(rows: Sequence[ParsedRow]) -> int:
    """Номеров по списку: гости, названные соседями друг друга, — один номер."""
    return len(room_groups(rows))


def room_groups(rows: Sequence[GuestNames]) -> list[list[int]]:
    """Номера по списку — индексы строк гостей одного номера, по порядку строк. Сосед ищется
    по «фамилия имя», «имя фамилия» или по фамилии, если она в списке одна."""
    parent = list(range(len(rows)))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    names: dict[str, set[int]] = defaultdict(set)
    for index, row in enumerate(rows):
        last = row.last_name.lower()
        first = (row.first_name or "").lower()
        for variant in (f"{last} {first}", f"{first} {last}", last):
            names[" ".join(variant.replace("ё", "е").split())].add(index)
    for index, row in enumerate(rows):
        if not row.roommate:
            continue
        mates = names.get(" ".join(row.roommate.lower().replace("ё", "е").split()), set())
        if len(mates) == 1 and (mate := next(iter(mates))) != index:
            parent[root(index)] = root(mate)
    groups: dict[int, list[int]] = defaultdict(list)
    for index in range(len(rows)):
        groups[root(index)].append(index)
    return sorted(groups.values(), key=lambda group: group[0])


def content_hash(rows: Sequence[ParsedRow]) -> str:
    """Отпечаток строк без номеров строк файла: тот же список с другой пустой строкой — тот же."""
    payload = [
        [
            row.last_name,
            row.first_name,
            row.room_type,
            row.check_in and row.check_in.isoformat(),
            row.check_out and row.check_out.isoformat(),
            row.roommate,
            row.note,
        ]
        for row in rows
    ]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def _stay(row: RowLike) -> tuple[str, date | None, date | None]:
    return ((row.room_type or "").casefold(), row.check_in, row.check_out)


def same_guest(one: RowLike, other: RowLike) -> bool:
    """Тот же гость с теми же типом номера и датами."""
    return name_key(one) == name_key(other) and _stay(one) == _stay(other)


@dataclass
class Matching[Row: RowLike]:
    """Итог сопоставления двух версий: пары тех же гостей и остатки."""

    same: list[tuple[Row, Row]] = field(default_factory=list)
    changed: list[tuple[Row, Row]] = field(default_factory=list)
    replaced: list[tuple[Row, Row]] = field(default_factory=list)
    removed: list[Row] = field(default_factory=list)
    added: list[Row] = field(default_factory=list)


def match_versions[Row: RowLike](old: Sequence[Row], new: Sequence[Row]) -> Matching[Row]:
    """Сопоставить строки прежней и новой версии (см. докстринг модуля)."""
    result: Matching[Row] = Matching()
    waiting: dict[str, list[Row]] = defaultdict(list)
    for row in old:
        waiting[name_key(row)].append(row)
    left_new: list[Row] = []
    for row in new:
        bucket = waiting.get(name_key(row))
        if bucket:
            before = bucket.pop(0)
            (result.same if _stay(before) == _stay(row) else result.changed).append((before, row))
        else:
            left_new.append(row)
    left_old = [row for bucket in waiting.values() for row in bucket]
    for row in left_new:
        twin = next(
            (index for index, old_row in enumerate(left_old) if _stay(old_row) == _stay(row)), None
        )
        if twin is None:
            result.added.append(row)
        else:
            result.replaced.append((left_old.pop(twin), row))
    result.removed.extend(left_old)
    return result
