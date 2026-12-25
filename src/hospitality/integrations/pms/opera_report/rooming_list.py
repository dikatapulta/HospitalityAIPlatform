"""Файл «Rooming List Import» OPERA 5.6: список гостей группы для импорта в блок (spec 0100 §2).

Импорт принимает только XML по образцу `RoomingListImport.1.0.xml` из папки ORS сервера Opera
и только создаёт брони. Поля записи — по справке Oracle для OPERA 5.6 «Rooming List Imports»:
обязательные `recordNumber`, `guestLastName`, `arrivalDate`, `departureDate`, `numberRooms` и
`numberAdults`; необязательные `blockCode` (обязан совпасть с блоком, в который импортируют),
`guestFirstName`, `roomType` (код категории), `shareRecordNumber` (номер записи соседа). Даты —
`mm/dd/yyyy`. Порядок полей — как в справке: если XSD задаёт последовательность, он важен.
Одна запись — один гость: у каждого `numberRooms` и `numberAdults` — 1.

**Не сверено с образцом:** имена обёрток `ROOT_TAG` и `RECORD_TAG` справка не называет — их
видно только в самом образце и в XSD рядом с ним. До тестовой группы у отеля
(`docs/runbooks/opera-rooming-import.md`) их сверяют и правят здесь, в двух константах.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from typing import Final
from xml.etree import ElementTree as ET

from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.pms_rooming import PmsRoomingRow, check_rooming_list

ROOT_TAG: Final = "roomingList"
RECORD_TAG: Final = "reservation"
CONTENT_TYPE: Final = "application/xml"

# Знаки, которых в XML 1.0 быть не может даже экранированными: импорт отверг бы файл целиком.
_NOT_XML: Final = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_NOT_FILENAME: Final = re.compile(r"[^A-Za-z0-9_-]+")


def _day(value: date) -> str:
    return f"{value:%m/%d/%Y}"


def _record(parent: ET.Element, block_code: str, row: PmsRoomingRow) -> None:
    fields = (
        ("recordNumber", str(row.record_number)),
        ("blockCode", block_code),
        ("guestLastName", row.last_name),
        ("guestFirstName", row.first_name),
        ("arrivalDate", _day(row.arrival)),
        ("departureDate", _day(row.departure)),
        ("roomType", row.room_type),
        ("numberRooms", "1"),
        ("numberAdults", "1"),
        ("shareRecordNumber", str(row.share_with) if row.share_with is not None else None),
    )
    record = ET.SubElement(parent, RECORD_TAG)
    for tag, value in fields:
        if value is not None:
            ET.SubElement(record, tag).text = _NOT_XML.sub("", value)


def render_rooming_list_xml(block_code: str, rows: Sequence[PmsRoomingRow]) -> ExportFile:
    """Файл импорта: те же строки — те же байты."""
    check_rooming_list(block_code, rows)
    root = ET.Element(ROOT_TAG)
    for row in rows:
        _record(root, block_code, row)
    ET.indent(root)
    return ExportFile(
        filename=f"rooming-list-{_NOT_FILENAME.sub('-', block_code)}.xml",
        content_type=CONTENT_TYPE,
        content=ET.tostring(root, encoding="UTF-8", xml_declaration=True),
    )
