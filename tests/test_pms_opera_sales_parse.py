"""Разбор отчётов Opera для «Продаж»: наличие по категориям и блоки (spec 0100 §2, ADR-004).

Общее с другими файлами адаптера (кодировка, разделитель, даты) — `test_pms_opera_parse.py`;
здесь — колонки и правила двух новых файлов. Отказ — всему файлу, причина — класс и строка.
"""

from __future__ import annotations

from datetime import date

import pytest

from hospitality.integrations.pms.opera_report.parse import ReportRejectedError
from hospitality.integrations.pms.opera_report.parse_sales import (
    MAX_TYPE_AVAILABILITY_NIGHTS,
    parse_availability_by_type,
    parse_blocks,
)
from hospitality.shared.ports.pms_sales import PmsBlockRoomType

TYPES = "date,room_type,free_rooms"
BLOCKS = "block_code,arrival,departure,status,room_type,rooms,picked_up"


def file(header: str, *lines: str) -> bytes:
    return ("\n".join([header, *lines]) + "\n").encode()


def rejected(parse: object, body: bytes) -> tuple[str, int | None]:
    assert callable(parse)
    with pytest.raises(ReportRejectedError) as caught:
        parse(body)
    return caught.value.reason, caught.value.line


def test_availability_by_type_in_any_row_order_comes_sorted() -> None:
    body = file(
        "free_rooms;room_type;date",
        "3;STD;11.04.2027",
        "-2;DBL;2027-04-10",
        "0;STD;2027-04-10",
        "5;DBL;2027-04-11",
        "",
    )

    rows = parse_availability_by_type(body)

    assert [(row.night, row.room_type, row.free_rooms) for row in rows] == [
        (date(2027, 4, 10), "DBL", -2),
        (date(2027, 4, 10), "STD", 0),
        (date(2027, 4, 11), "DBL", 5),
        (date(2027, 4, 11), "STD", 3),
    ]


@pytest.mark.parametrize(
    ("body", "reason", "line"),
    [
        (file("date,room_type,free_rooms,guest_name", "2027-04-10,STD,1,X"), "type_columns", 1),
        (file("date,free_rooms", "2027-04-10,1"), "type_columns", 1),
        (file("date,room_type,room_type", "2027-04-10,STD,STD"), "header", 1),
        (file(TYPES, "2027-04-10,STD,1", "2027-04-10,STD,2"), "duplicate_type_night", 3),
        (file(TYPES, "2027-04-10,STD,1", "2027-04-12,STD,2"), "type_gap", None),
        # У второй ночи нет DBL: «нет строки» не значит «мест нет».
        (file(TYPES, "2027-04-10,STD,1", "2027-04-10,DBL,1", "2027-04-11,STD,1"), "type_gap", None),
        (file(TYPES), "type_nights_count", None),
        (file(TYPES, "2027-04-10,STD,1.5"), "free_rooms", 2),
        (file(TYPES, "2027-04-10,,1"), "empty_cell", 2),
        (file(TYPES, f"2027-04-10,{'S' * 21},1"), "room_type", 2),
        (file(TYPES, "2027-04-10,STD"), "row_shape", 2),
    ],
)
def test_availability_by_type_refuses_the_whole_file(
    body: bytes, reason: str, line: int | None
) -> None:
    assert rejected(parse_availability_by_type, body) == (reason, line)


def test_availability_by_type_horizon_is_capped() -> None:
    nights = MAX_TYPE_AVAILABILITY_NIGHTS + 1
    first = date(2027, 1, 1).toordinal()
    lines = [f"{date.fromordinal(first + day).isoformat()},STD,1" for day in range(nights)]

    assert rejected(parse_availability_by_type, file(TYPES, *lines)) == ("type_nights_count", None)


def test_blocks_gather_room_types_and_optional_columns() -> None:
    body = file(
        "block_code\tarrival\tdeparture\tstatus\tcutoff_date\troom_type\trooms\tpicked_up\tarrived",
        "ACME0410\t2027-04-10\t2027-04-13\tDEF\t2027-03-27\tSTD\t20\t18\t0",
        "ACME0410\t2027-04-10\t2027-04-13\tDEF\t2027-03-27\tDBL\t10\t12\t0",
        "TOUR0501\t01.05.2027\t03.05.2027\tTEN\t\tSTD\t15\t0\t0",
    )

    acme, tour = parse_blocks(body)

    assert acme.block_code == "ACME0410"
    assert (acme.arrival, acme.departure, acme.status) == (
        date(2027, 4, 10),
        date(2027, 4, 13),
        "DEF",
    )
    assert acme.cutoff == date(2027, 3, 27)
    # Подобрано больше, чем в блоке, — расхождение для человека, а не отказ файлу.
    assert acme.room_types == (
        PmsBlockRoomType(room_type="DBL", rooms=10, picked_up=12, arrived=0, cancelled=None),
        PmsBlockRoomType(room_type="STD", rooms=20, picked_up=18, arrived=0, cancelled=None),
    )
    assert tour.cutoff is None


def test_a_header_only_blocks_file_means_no_blocks() -> None:
    assert parse_blocks(file(BLOCKS)) == ()


@pytest.mark.parametrize(
    ("body", "reason", "line"),
    [
        # Название группы или имя — лишняя колонка: отказ всему файлу (ADR-004).
        (
            file(f"{BLOCKS},block_name", "A1,2027-04-10,2027-04-12,DEF,STD,5,1,ACME"),
            "block_extra_column",
            1,
        ),
        (file("block_code,arrival,departure,status,room_type,rooms"), "block_missing_column", 1),
        (file(BLOCKS, "A1,2027-04-12,2027-04-10,DEF,STD,5,1"), "dates_order", 2),
        (file(BLOCKS, "A1,2027-04-10,2027-04-12,DEF,STD,-5,1"), "block_count", 2),
        (file(BLOCKS, "A1,2027-04-10,2027-04-12,DEF,STD,5,"), "empty_cell", 2),
        (file(BLOCKS, f"{'A' * 21},2027-04-10,2027-04-12,DEF,STD,5,1"), "block_code", 2),
        (file(BLOCKS, f"A1,2027-04-10,2027-04-12,{'D' * 21},STD,5,1"), "block_status", 2),
        (
            file(
                BLOCKS,
                "A1,2027-04-10,2027-04-12,DEF,STD,5,1",
                "A1,2027-04-10,2027-04-12,TEN,DBL,5,1",
            ),
            "block_mismatch",
            3,
        ),
        (
            file(
                BLOCKS,
                "A1,2027-04-10,2027-04-12,DEF,STD,5,1",
                "A1,2027-04-10,2027-04-12,DEF,STD,6,1",
            ),
            "duplicate_block_type",
            3,
        ),
        (file(f"{BLOCKS},arrived", "A1,2027-04-10,2027-04-12,DEF,STD,5,1,"), "empty_cell", 2),
        (
            file(f"{BLOCKS},cutoff_date", "A1,2027-04-10,2027-04-12,DEF,STD,5,1,31.02.2027"),
            "date",
            2,
        ),
    ],
)
def test_blocks_refuse_the_whole_file(body: bytes, reason: str, line: int | None) -> None:
    assert rejected(parse_blocks, body) == (reason, line)


def test_the_reason_names_no_file_content() -> None:
    body = file(f"{BLOCKS},block_name", "A1,2027-04-10,2027-04-12,DEF,STD,5,1,Ivanov wedding")

    with pytest.raises(ReportRejectedError) as caught:
        parse_blocks(body)

    assert "Ivanov" not in str(caught.value)
    assert "block_extra_column" in str(caught.value)
