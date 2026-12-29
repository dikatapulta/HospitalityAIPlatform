"""Контрактные тесты порта PMS: файл списка гостей группы (spec 0100 §2, R-7, ADR-007).

Один набор на все адаптеры: файл несёт ровно переданные строки, список, который PMS не разберёт,
— `ValueError`. Свой читатель файла у каждого адаптера: у Fake — JSON, у Opera — XML импорта
«Rooming List Import» (`_opera`). Имена полей XML — по справке Oracle; обёртки `ROOT_TAG` и
`RECORD_TAG` с образцом отеля ещё не сверены, поэтому тест берёт их из адаптера.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from xml.etree import ElementTree as ET

import pytest

from hospitality.integrations.pms import FakePmsAdapter, OperaReportPmsAdapter
from hospitality.integrations.pms.opera_report.rooming_list import RECORD_TAG, ROOT_TAG
from hospitality.shared.ports.pms import PmsPort
from hospitality.shared.ports.pms_rooming import PmsRoomingRow, is_room_type_code

_IN, _OUT = date(2027, 4, 9), date(2027, 4, 12)
_ROWS = (
    PmsRoomingRow(10_001, "Иванов", "Иван", _IN, _OUT, room_type="DBL"),
    PmsRoomingRow(10_002, "O'Brien & <Sons>", None, _IN, _OUT, share_with=10_001),
)

type Listed = tuple[str, list[PmsRoomingRow]]


def _fake(content: bytes) -> Listed:
    payload = json.loads(content)
    return payload["block_code"], [
        PmsRoomingRow(
            **{
                **row,
                "arrival": date.fromisoformat(row["arrival"]),
                "departure": date.fromisoformat(row["departure"]),
            }
        )
        for row in payload["rows"]
    ]


def _day(value: str) -> date:
    month, day, year = value.split("/")
    return date(int(year), int(month), int(day))


def _opera(content: bytes) -> Listed:
    root = ET.fromstring(content)
    assert root.tag == ROOT_TAG
    rows, blocks = [], set()
    for record in root:
        assert record.tag == RECORD_TAG
        fields = {item.tag: item.text or "" for item in record}
        assert (fields["numberRooms"], fields["numberAdults"]) == ("1", "1")
        blocks.add(fields["blockCode"])
        share = fields.get("shareRecordNumber")
        rows.append(
            PmsRoomingRow(
                record_number=int(fields["recordNumber"]),
                last_name=fields["guestLastName"],
                first_name=fields.get("guestFirstName"),
                arrival=_day(fields["arrivalDate"]),
                departure=_day(fields["departureDate"]),
                room_type=fields.get("roomType"),
                share_with=int(share) if share else None,
            )
        )
    [block] = blocks
    return block, rows


type Adapter = tuple[Callable[[], PmsPort], Callable[[bytes], Listed]]
ADAPTERS: dict[str, Adapter] = {
    "fake": (FakePmsAdapter, _fake),
    "opera_report": (lambda: OperaReportPmsAdapter(max_guests=20), _opera),
}


@pytest.fixture(params=sorted(ADAPTERS))
def adapter(request: pytest.FixtureRequest) -> tuple[PmsPort, Callable[[bytes], Listed]]:
    build, read = ADAPTERS[request.param]
    return build(), read


async def test_the_file_carries_exactly_the_rows(
    adapter: tuple[PmsPort, Callable[[bytes], Listed]],
) -> None:
    port, read = adapter

    exported = await port.render_rooming_list("ACME0410", _ROWS)

    assert read(exported.content) == ("ACME0410", list(_ROWS))
    assert exported.filename and exported.content_type
    # Те же строки — те же байты.
    assert (await port.render_rooming_list("ACME0410", _ROWS)).content == exported.content


@pytest.mark.parametrize(
    ("block", "rows"),
    [
        ("ACME0410", ()),
        ("", _ROWS),
        (" ACME", _ROWS),
        ("A" * 21, _ROWS),
        # Номер записи дважды; сосед не из файла; сосед соседа.
        ("ACME0410", (_ROWS[0], _ROWS[0])),
        ("ACME0410", (_ROWS[1],)),
        (
            "ACME0410",
            (*_ROWS, PmsRoomingRow(10_003, "Петров", None, _IN, _OUT, share_with=10_002)),
        ),
    ],
)
async def test_a_list_the_pms_cannot_read_is_refused(
    adapter: tuple[PmsPort, Callable[[bytes], Listed]], block: str, rows: tuple[PmsRoomingRow, ...]
) -> None:
    with pytest.raises(ValueError):
        await adapter[0].render_rooming_list(block, rows)


async def test_opera_xml_has_american_dates_and_no_foreign_characters() -> None:
    """Даты — mm/dd/yyyy; управляющий знак из файла клиента не ломает XML; имя файла — без
    пробелов и косых черт кода блока."""
    row = PmsRoomingRow(1, "Ива\x01нов", None, _IN, _OUT)

    exported = await OperaReportPmsAdapter(max_guests=20).render_rooming_list("AC/ME 04", [row])

    text = exported.content.decode()
    assert "<arrivalDate>04/09/2027</arrivalDate>" in text
    assert "<guestLastName>Иванов</guestLastName>" in text
    assert "guestFirstName" not in text and "roomType" not in text
    assert exported.filename == "rooming-list-AC-ME-04.xml"


def test_rows_check_themselves() -> None:
    assert is_room_type_code("DBL") and is_room_type_code("2BR_SUP")
    assert not is_room_type_code("Стандарт") and not is_room_type_code("Double room")
    for broken in (
        {"last_name": " "},
        {"departure": _IN},
        {"record_number": 0},
        {"room_type": "Стандарт"},
        {"first_name": "И" * 101},
    ):
        fields = {
            "record_number": 1,
            "last_name": "Иванов",
            "first_name": None,
            "arrival": _IN,
            "departure": _OUT,
            **broken,
        }
        with pytest.raises(ValueError):
            PmsRoomingRow(**fields)  # type: ignore[arg-type]
