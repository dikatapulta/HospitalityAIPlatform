"""Чего окно Word и Excel не умеет показать точно, то оно называет (spec 0077 §5.2, #1926):
зачёркнутая часть суммы, картинки листа, колонтитулы, рисунок без запасной картинки.

Разметка — как её пишет сам Excel и Word; общий разбор — `tests/test_office_view.py`.
"""

from __future__ import annotations

import io

import pytest
from PIL import Image

from hospitality.platform.office_view import (
    GapKind,
    GridCell,
    OfficeError,
    OfficeProblem,
    Paragraph,
    read_office,
)
from hospitality.staff_portal.memos_office_view import gap_lines
from tests import office_files as office
from tests.office_files import docx, paragraph, xlsx
from tests.test_file_content import make_png


def _shared(content: str, style: int = office.PLAIN) -> GridCell | str:
    """Ячейка A1 с общей строкой `content` — содержимым `si`."""
    book = xlsx({"Л": office.rows(f'<c r="A1" s="{style}" t="s"><v>0</v></c>')}, strings=[content])
    [sheet] = read_office(book).document.sheets
    return sheet.rows[0].cells[0]


def _looks(cell: GridCell | str) -> list[tuple[str, bool, bool]]:
    assert isinstance(cell, GridCell)
    return [(run.text, run.bold, run.strike) for run in cell.runs]


# --- Зачёркнутая часть ячейки -------------------------------------------------


def test_struck_part_of_a_cell_stays_struck() -> None:
    """«~~100 000~~ 120 000»: старая сумма зачёркнута, новая — нет."""
    cell = _shared(office.STRUCK_RUN + office.PLAIN_RUN)
    assert isinstance(cell, GridCell) and cell.text == "100 000 120 000"
    assert _looks(cell) == [("100 000", False, True), (" 120 000", False, False)]


def test_inline_text_keeps_its_pieces_and_a_piece_without_properties_is_like_the_cell() -> None:
    """Кусок без своих свойств — вида ячейки: у жирной ячейки он жирный."""
    content = f'<is><r><t xml:space="preserve">Итого: </t></r>{office.STRUCK_RUN}</is>'
    cell = f'<c r="A1" s="{office.BOLD}" t="inlineStr">{content}</c>'
    [sheet] = read_office(xlsx({"Л": office.rows(cell)})).document.sheets
    assert _looks(sheet.rows[0].cells[0]) == [("Итого: ", True, False), ("100 000", False, True)]


def test_piece_without_properties_after_a_struck_one_is_like_the_cell() -> None:
    """Так пишут выгрузки программ (Apache POI, ExcelJS): новая сумма без своих свойств — вида
    ячейки, а не зачёркнута вслед за старой."""
    plain = '<r><t xml:space="preserve"> 120 000</t></r>'
    assert _looks(_shared(office.STRUCK_RUN + plain)) == [
        ("100 000", False, True),
        (" 120 000", False, False),
    ]
    price = '<r><t xml:space="preserve">Цена </t></r>'
    assert _looks(_shared(price + office.STRUCK_RUN + plain, office.BOLD)) == [
        ("Цена ", True, False),
        ("100 000", False, True),
        (" 120 000", True, False),
    ]


def test_cell_without_struck_part_is_unchanged() -> None:
    """Ложное срабатывание: куски одного вида и обычная строка остаются одной ячейкой."""
    assert _shared('<r><rPr><sz val="11"/></rPr><t>100 000</t></r>' + office.PLAIN_RUN) == (
        "100 000 120 000"
    )
    assert _shared("<t>120 000</t>") == "120 000"
    whole = _shared(office.STRUCK_RUN.replace("100 000", "зря"))
    assert isinstance(whole, GridCell) and (whole.text, whole.strike, whole.runs) == (
        "зря",
        True,
        [],
    )
    reading = _shared('<t>Иванов</t><rPh sb="0" eb="1"><t>イ</t></rPh>')
    assert reading == "Иванов"


# --- Картинки листа -----------------------------------------------------------


def test_sheet_pictures_stand_under_the_table_in_their_order() -> None:
    """Фото товара — под таблицей, по месту на листе, с ячейкой; EMF не показать — назван."""
    anchors = (
        office.anchor(1, 1, "b.png", 200)
        + office.anchor(0, 1, "a.png")
        + office.anchor(4, 0, "c.emf")
    )
    media = {"a.png": make_png((9, 9)), "b.png": make_png((20, 10)), "c.emf": b"\x01\x00\x00\x00"}
    shown = read_office(office.sheet_pictures(anchors, media))
    [sheet] = shown.document.sheets
    assert [(item.place, item.width) for item in sheet.pictures] == [("B1", 0), ("B2", 200)]
    sizes = [Image.open(io.BytesIO(shown.images[item.image])).size for item in sheet.pictures]
    assert sizes == [(9, 9), (20, 10)]
    assert all(Image.open(io.BytesIO(image)).format == "WEBP" for image in shown.images)
    gaps = [(gap.kind, gap.sheet, gap.count) for gap in shown.document.gaps]
    assert gaps == [(GapKind.SHEET_PICTURES, "Цены", 2), (GapKind.PICTURE, "Цены", 1)]
    assert gap_lines(shown.document) == [
        "На листе «Цены» не показано: картинки (1).",
        "На листе «Цены» картинки (2) стоят под таблицей, а не на своих местах; у каждой "
        "подписана ячейка, где она в файле.",
    ]


def test_one_picture_twice_on_the_sheet_is_sent_once() -> None:
    shown = read_office(
        office.sheet_pictures(office.anchor(0, 0, "a.png") * 2, {"a.png": make_png((9, 9))})
    )
    assert [item.image for item in shown.document.sheets[0].pictures] == [0, 0]
    assert len(shown.images) == 1


def test_sheet_pictures_share_the_ceilings_of_word(monkeypatch: pytest.MonkeyPatch) -> None:
    book = office.sheet_pictures(office.anchor(0, 0, "a.png"), {"a.png": make_png((9, 9))})
    monkeypatch.setattr("hospitality.platform.office_pictures.IMAGES_MAX_BYTES", 10)
    with pytest.raises(OfficeError) as caught:
        read_office(book)
    assert caught.value.problem is OfficeProblem.TOO_BIG


# --- Колонтитулы листа --------------------------------------------------------


def _footer(content: str) -> list[str]:
    sheet = office.rows(office.text("A1", "Счёт")) + content
    return gap_lines(read_office(xlsx({"Счёт": sheet})).document)


def test_sheet_header_is_named_and_switched_off_one_is_not() -> None:
    draft = '<headerFooter><oddHeader>&amp;C&amp;"Arial,Bold"ЧЕРНОВИК</oddHeader></headerFooter>'
    assert _footer(draft) == ["На листе «Счёт» не показано: колонтитулы."]
    even = "<headerFooter><evenFooter>Стр. &amp;P</evenFooter></headerFooter>"
    assert _footer(even) == []  # без «разных для чётных» Excel его не печатает
    assert _footer(even.replace("<headerFooter>", '<headerFooter differentOddEven="1">')) == [
        "На листе «Счёт» не показано: колонтитулы."
    ]
    assert _footer("<headerFooter><oddHeader></oddHeader></headerFooter>") == []


# --- Рисунок Word без запасной картинки ---------------------------------------


def test_drawing_without_a_spare_picture_is_named_a_shape() -> None:
    """Рисунок пером из другой программы: новый способ не читается, запасного нет — фигура."""
    ink = '<w:drawing><wp:inline><w14:contentPart r:id="ink"/></wp:inline></w:drawing>'
    body = paragraph(
        office.run("Подпись: ")
        + '<w:r xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml">'
        f'<mc:AlternateContent><mc:Choice Requires="wpi">{ink}</mc:Choice>'
        "</mc:AlternateContent></w:r>"
    )
    shown = read_office(docx(body))
    [line] = shown.document.blocks
    assert isinstance(line, Paragraph) and [run.text for run in line.runs] == ["Подпись: "]
    assert [(gap.kind, gap.count) for gap in shown.document.gaps] == [(GapKind.SHAPE, 1)]
    assert gap_lines(shown.document) == ["Не показано: фигуры и линии (1)."]
