"""Разбор отчёта Opera «выручка по источникам» (spec 0100 §2, ADR-004).

Общее с другими файлами адаптера (кодировка, разделитель, даты) — `test_pms_opera_parse.py`;
здесь — колонки и правила файла. Отказ — всему файлу, причина — класс и строка, без содержимого.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from hospitality.integrations.pms.opera_report.parse import ReportRejectedError
from hospitality.integrations.pms.opera_report.parse_production import parse_production

HEADER = "month,segment,source,company,room_nights,revenue"
ROW = "2027-04-01,GRP,TA,Agency,60,1200000"


def file(header: str, *lines: str) -> bytes:
    return ("\n".join([header, *lines]) + "\n").encode()


def test_months_companies_and_private_guests() -> None:
    body = file(
        "revenue;month;company;segment;source;room_nights",
        "7000000,25;01.04.2027;;IND;WEB;200",
        '-15000;2027-04-01;"ТОО ""Пример""";IND;WEB;0',
        "1800000.5;2027-03-01;Agency;GRP;TA;90",
        "",
    )

    rows = parse_production(body)

    assert [(r.month, r.segment, r.company, r.room_nights, r.revenue) for r in rows] == [
        (date(2027, 3, 1), "GRP", "Agency", 90, Decimal("1800000.5")),
        (date(2027, 4, 1), "IND", None, 200, Decimal("7000000.25")),
        (date(2027, 4, 1), "IND", 'ТОО "Пример"', 0, Decimal("-15000")),
    ]


@pytest.mark.parametrize(
    ("body", "reason", "line"),
    [
        # Имя гостя или бронь — отказ всему файлу, как у снимка «кто в доме».
        (file(HEADER + ",guest_name", ROW + ",X"), "production_columns", 1),
        (file("month,segment,source,room_nights,revenue", "x"), "production_columns", 1),
        (file(HEADER + ",month", ROW + ",x"), "header", 1),
        (file(HEADER, "2027-04-01,GRP,TA,Agency,60"), "row_shape", 2),
        (file(HEADER, "2027-04-01,,TA,Agency,60,1"), "empty_cell", 2),
        (file(HEADER, "2027-04-15,GRP,TA,Agency,60,1"), "production_month", 2),
        (file(HEADER, "04.2027,GRP,TA,Agency,60,1"), "date", 2),
        (file(HEADER, f"2027-04-01,{'G' * 21},TA,Agency,60,1"), "production_code", 2),
        (file(HEADER, f"2027-04-01,GRP,TA,{'A' * 101},60,1"), "company", 2),
        (file(HEADER, "2027-04-01,GRP,TA,Agency,-1,1"), "room_nights", 2),
        (file(HEADER, "2027-04-01,GRP,TA,Agency,1.5,1"), "room_nights", 2),
        (file(HEADER, "2027-04-01,GRP,TA,Agency,60,1 200 000"), "revenue", 2),
        (file(HEADER, "2027-04-01,GRP,TA,Agency,60,1e6"), "revenue", 2),
        (file(HEADER, ROW, ROW), "duplicate_production_row", 3),
        (file(HEADER, "2027-04-01,GRP,TA,Age\x00ncy,60,1"), "encoding", 2),
        # Пустой отчёт — сбой выгрузки, а не «отель ничего не продал».
        (file(HEADER), "production_rows_count", None),
        (
            file(HEADER, *(f"{2020 + n // 12}-{n % 12 + 1:02}-01,G,T,,1,1" for n in range(25))),
            "production_rows_count",
            None,
        ),
    ],
)
def test_wrong_file_is_rejected_whole(body: bytes, reason: str, line: int | None) -> None:
    with pytest.raises(ReportRejectedError) as caught:
        parse_production(body)

    assert (caught.value.reason, caught.value.line) == (reason, line)
    assert "Agency" not in str(caught.value)
