"""Состав файла списка гостей для PMS и памятка «Поправить в PMS руками» — без базы
(spec 0100 §2, #1521).

В файл идут строки последней версии без отметки и с «PMS не приняла»: «В PMS» и «Поправить
в PMS руками» PMS уже держит, и вторая загрузка создала бы вторую бронь. Гость без фамилии или
без дат проживания в файл не попадает — PMS отвергла бы его, — номера таких строк названы.

Номер записи — «версия × 10 000 + место строки»: у гостя одной версии он один во всех файлах,
у разных версий не совпадает. Соседи по номеру (`rooming_parse.room_groups`) из одного файла
ссылаются на первого из них; сосед, которого PMS уже держит, в файле не назван — подселить
к нему можно только руками, это строка памятки.

Тип номера в списке — слова клиента; в файл идёт только то, что похоже на код категории PMS
(`is_room_type_code`), остальные типы названы: их проставляют в PMS.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from hospitality.modules.sales.group_models import PmsRowStatus, SalesRoomingRow
from hospitality.modules.sales.group_retention import SCRUBBED_GUEST
from hospitality.modules.sales.rooming_parse import room_groups
from hospitality.modules.sales.rooming_state import InPms
from hospitality.shared.ports.pms_rooming import PmsRoomingRow, is_room_type_code

_RECORDS_PER_VERSION: Final = 10_000
_HELD: Final = frozenset({PmsRowStatus.ACCEPTED, PmsRowStatus.MANUAL})


@dataclass(frozen=True, slots=True)
class ComposedRooming:
    """`skipped_lines` — строки списка, которые PMS не примет; `plain_types` — типы номера без
    кода; `joins` — пары «новый гость, сосед уже в PMS»."""

    rows: tuple[PmsRoomingRow, ...]
    skipped_lines: tuple[int, ...]
    plain_types: tuple[str, ...]
    joins: tuple[tuple[SalesRoomingRow, SalesRoomingRow], ...]


def _named(row: SalesRoomingRow) -> bool:
    return bool(row.last_name.strip()) and row.last_name != SCRUBBED_GUEST


def compose_rooming(version: int, rows: Sequence[SalesRoomingRow]) -> ComposedRooming:
    """Строки файла по последней версии списка (в порядке `line`)."""

    def record(index: int) -> int:
        return version * _RECORDS_PER_VERSION + index + 1

    result: dict[int, PmsRoomingRow] = {}
    skipped: list[int] = []
    plain: dict[str, None] = {}
    joins: list[tuple[SalesRoomingRow, SalesRoomingRow]] = []
    for group in room_groups(rows):
        held = next((rows[index] for index in group if rows[index].pms_status in _HELD), None)
        first: int | None = None
        for index in group:
            row = rows[index]
            if row.pms_status in _HELD:
                continue
            check_in, check_out = row.check_in, row.check_out
            if not _named(row) or check_in is None or check_out is None or check_out <= check_in:
                skipped.append(row.line)
                continue
            room_type = (row.room_type or "").strip()
            if room_type and not is_room_type_code(room_type):
                plain[room_type] = None
            result[index] = PmsRoomingRow(
                record_number=record(index),
                last_name=row.last_name,
                first_name=row.first_name,
                arrival=check_in,
                departure=check_out,
                room_type=room_type if is_room_type_code(room_type) else None,
                share_with=record(first) if first is not None else None,
            )
            if first is None:
                first = index
                if held is not None:
                    joins.append((row, held))
    return ComposedRooming(
        rows=tuple(result[index] for index in sorted(result)),
        skipped_lines=tuple(sorted(skipped)),
        plain_types=tuple(plain),
        joins=tuple(joins),
    )


def manual_rows(
    rows: Sequence[SalesRoomingRow], guests: Mapping[uuid.UUID, InPms]
) -> list[tuple[SalesRoomingRow, SalesRoomingRow]]:
    """Строки «Поправить в PMS руками»: что держит PMS → как стало в списке."""
    return [
        (guests[row.id].row, row)
        for row in rows
        if row.pms_status is PmsRowStatus.MANUAL and row.id in guests
    ]
