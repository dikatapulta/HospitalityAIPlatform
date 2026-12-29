"""Список гостей группы (spec 0098 §6, §11): колонки шаблона, замечания, версии, «Что
изменилось», результат загрузки в PMS по строкам, ERR-SALES-004."""

from __future__ import annotations

import io
import uuid
import zipfile
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.rooming_parse import (
    ParsedRow,
    RoomingFileError,
    match_versions,
    parse_rooming,
    rooms_needed,
)
from hospitality.modules.sales.tests.conftest import Hotel, create, hotel_today, rooms_inquiry
from hospitality.platform.file_table import TableRow, read_table
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Code = sales_api.RoomingRemarkCode
HEADER = "Фамилия;Имя;Тип номера;Заезд;Выезд;Сосед по номеру;Примечание"
_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def _d(day: date) -> str:
    return day.strftime("%d.%m.%Y")


def _csv(*lines: str) -> bytes:
    return "\n".join((HEADER, *lines)).encode()


def _xlsx(rows: list[list[str]]) -> bytes:
    """Книга одного листа со строками-ячейками inlineStr."""
    sheet = "".join(
        f'<row r="{number}">'
        + "".join(
            f'<c r="{chr(65 + col)}{number}" t="inlineStr"><is><t>{value}</t></is></c>'
            for col, value in enumerate(cells)
        )
        + "</row>"
        for number, cells in enumerate(rows, start=1)
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{_MAIN}" xmlns:r="{_REL}">'
            '<sheets><sheet name="Гости" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{_PKG}">'
            '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{_MAIN}"><sheetData>{sheet}</sheetData></worksheet>',
        )
    return buffer.getvalue()


def _rows(*cells: tuple[str, ...]) -> tuple[TableRow, ...]:
    return tuple(TableRow(line=index, cells=row) for index, row in enumerate(cells, start=1))


def test_only_template_columns_are_read_and_remarks_do_not_block() -> None:
    check_in = date(2027, 3, 1)
    table = read_table(
        _xlsx(
            [
                ["Список группы «Конференция»"],
                ["Паспорт", "Фамилия", "Имя", "Дата рождения", "Тип номера", "Заезд"],
                ["N123", "Иванов", "Иван", "01.01.1990", "Стандарт", ""],
                ["N124", "", "Пётр", "02.02.1991", "Стандарт", "28.02.2027"],
                ["N125", "Иванов", "Иван", "01.01.1990", "Люкс", "31.02.2027"],
            ]
        )
    )
    parsed = parse_rooming(
        table, group_check_in=check_in, group_check_out=date(2027, 3, 4), rooms_planned=2
    )
    first = parsed.rows[0]
    assert (first.last_name, first.first_name, first.room_type, first.check_in) == (
        "Иванов",
        "Иван",
        "Стандарт",
        check_in,
    )
    assert "N123" not in repr(parsed.rows) and "1990" not in repr(parsed.rows)
    assert {(item.code, item.line) for item in parsed.remarks} == {
        (Code.EMPTY_LAST_NAME, 4),
        (Code.DATES_OUTSIDE, 4),
        (Code.BAD_DATE, 5),
        (Code.DUPLICATE, 5),
        (Code.TOO_MANY_ROOMS, None),
    }


def test_full_name_column_and_roommates_share_a_room() -> None:
    table = _rows(
        ("ФИО", "Сосед"),
        ("Иванов Иван", "Петров Пётр"),
        ("Петров Пётр", "Иванов Иван"),
        ("Сидорова Анна", "ребёнок"),
    )
    parsed = parse_rooming(table, group_check_in=None, group_check_out=None, rooms_planned=None)
    assert [(row.last_name, row.first_name) for row in parsed.rows] == [
        ("Иванов", "Иван"),
        ("Петров", "Пётр"),
        ("Сидорова", "Анна"),
    ]
    assert rooms_needed(parsed.rows) == parsed.rooms_count == 2


def test_not_a_guest_list_is_refused() -> None:
    with pytest.raises(RoomingFileError):
        parse_rooming(
            _rows(("Номер", "Сумма"), ("1", "2")),
            group_check_in=None,
            group_check_out=None,
            rooms_planned=None,
        )
    with pytest.raises(RoomingFileError):
        parse_rooming(
            _rows(("Фамилия", "Имя")), group_check_in=None, group_check_out=None, rooms_planned=None
        )


def _guest(last: str, first: str, room: str = "Стандарт", day: int = 1) -> ParsedRow:
    return ParsedRow(1, last, first, room, date(2027, 3, day), date(2027, 3, 4), None, None)


def test_versions_compare_added_removed_replaced_and_changed() -> None:
    old = [_guest("Иванов", "Иван"), _guest("Петров", "Пётр"), _guest("Смирнов", "Олег", "Люкс")]
    new = [
        _guest("ИВАНОВ", " Иван "),
        _guest("Петров", "Пётр", day=2),
        _guest("Кузнецов", "Игорь", "Люкс"),
        _guest("Орлова", "Мария"),
    ]
    found = match_versions(old, new)
    assert len(found.same) == 1
    assert [(a.last_name, b.check_in) for a, b in found.changed] == [("Петров", date(2027, 3, 2))]
    assert [(a.last_name, b.last_name) for a, b in found.replaced] == [("Смирнов", "Кузнецов")]
    assert [row.last_name for row in found.added] == ["Орлова"]
    assert found.removed == []


async def test_upload_versions_diff_and_pms_marks(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(20))
    check_in = hotel_today() + timedelta(days=30)
    out = check_in + timedelta(days=3)
    first = _csv(
        f"Иванов;Иван;Стандарт;{_d(check_in)};{_d(out)};;",
        f"Петров;Пётр;Стандарт;{_d(check_in)};{_d(out)};;вегетарианец",
        f"Смирнов;Олег;Люкс;{_d(check_in)};{_d(out)};;",
    )
    with tenant_context(hotel.tenant_id):
        v1 = await sales_api.upload_rooming(hotel.rooms, group.id, first)
        assert (v1.version, v1.rows_count, v1.remarks) == (1, 3, [])
        again = await sales_api.upload_rooming(hotel.rooms, group.id, first + b"\n;;;;;;\n")
        assert (again.id, again.created) == (v1.id, False)
        rows = {row.last_name: row.id for row in v1.rows}
        await sales_api.mark_rooming_pms(
            hotel.rooms,
            group.id,
            sales_api.PmsMark(
                row_ids=[rows["Иванов"], rows["Петров"]], status=sales_api.PmsRowStatus.ACCEPTED
            ),
        )
        marked = await sales_api.mark_rooming_pms(
            hotel.rooms,
            group.id,
            sales_api.PmsMark(
                row_ids=[rows["Смирнов"]], status=sales_api.PmsRowStatus.REJECTED, reason="нет Люкс"
            ),
        )
        assert {row.last_name: row.pms_status for row in marked.rows} == {
            "Иванов": sales_api.PmsRowStatus.ACCEPTED,
            "Петров": sales_api.PmsRowStatus.ACCEPTED,
            "Смирнов": sales_api.PmsRowStatus.REJECTED,
        }
        second = _csv(
            f"Иванов;Иван;Стандарт;{_d(check_in)};{_d(out)};;",
            f"Петров;Пётр;Стандарт;{_d(check_in + timedelta(days=1))};{_d(out)};;",
            f"Кузнецов;Игорь;Люкс;{_d(check_in)};{_d(out)};;",
            f"Орлова;Мария;Стандарт;{_d(check_in)};{_d(out)};;",
        )
        v2 = await sales_api.upload_rooming(hotel.rooms, group.id, second)
        with pytest.raises(AppError) as old_row:
            await sales_api.mark_rooming_pms(
                hotel.rooms,
                group.id,
                sales_api.PmsMark(row_ids=[rows["Иванов"]], status=sales_api.PmsRowStatus.MANUAL),
            )
        diff = await sales_api.get_rooming_diff(hotel.rooms, group.id, 2)
        against_first = await sales_api.get_rooming_diff(hotel.rooms, group.id, 2, against=1)
        card = await sales_api.get_group(hotel.rooms, group.id)
    assert old_row.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
    # Тот же гость с теми же датами — уже в PMS; сменившего даты правят в PMS руками; Кузнецов
    # заменил того, кого PMS не приняла, — он новый.
    assert {row.last_name: row.pms_status for row in v2.rows} == {
        "Иванов": sales_api.PmsRowStatus.ACCEPTED,
        "Петров": sales_api.PmsRowStatus.MANUAL,
        "Кузнецов": None,
        "Орлова": None,
    }
    assert (diff.added, diff.removed, diff.replaced, diff.changed) == (1, 0, 1, 1)
    assert against_first == diff
    assert card.rooming is not None and card.rooming.version == 2
    assert card.rooming_versions == [2, 1] and card.diff == diff


async def test_rooming_refusals(hotel: Hotel) -> None:
    group = await create(hotel, rooms_inquiry(20))
    booking = await create(hotel, rooms_inquiry(3))
    with tenant_context(hotel.tenant_id):
        with pytest.raises(AppError) as unreadable:
            await sales_api.upload_rooming(hotel.rooms, group.id, b"\xd0\xcf\x11\xe0old xls")
        with pytest.raises(AppError) as no_names:
            await sales_api.upload_rooming(hotel.rooms, group.id, b"a;b\n1;2\n")
        with pytest.raises(AppError) as not_group:
            await sales_api.upload_rooming(hotel.rooms, booking.id, _csv("Иванов;Иван;;;;;"))
        with pytest.raises(AppError) as viewer:
            await sales_api.upload_rooming(hotel.viewer, group.id, _csv("Иванов;Иван;;;;;"))
        with pytest.raises(AppError) as events:
            await sales_api.upload_rooming(hotel.events, group.id, _csv("Иванов;Иван;;;;;"))
        with pytest.raises(AppError) as missing:
            await sales_api.get_rooming_diff(hotel.rooms, group.id, 1)
    assert unreadable.value.code == no_names.value.code == sales_api.ERR_SALES_ROOMING_UNREADABLE
    assert unreadable.value.status_code == 422
    assert not_group.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
    assert viewer.value.code == sales_api.ERR_SALES_FORBIDDEN
    assert events.value.code == missing.value.code == sales_api.ERR_SALES_NOT_FOUND


def test_pms_mark_needs_a_reason_when_rejected() -> None:
    with pytest.raises(ValidationError):
        sales_api.PmsMark.model_validate({"row_ids": [str(uuid.uuid4())], "status": "rejected"})
    cleared = sales_api.PmsMark.model_validate(
        {"row_ids": [str(uuid.uuid4())], "status": "accepted", "reason": "лишнее"}
    )
    assert cleared.reason is None
