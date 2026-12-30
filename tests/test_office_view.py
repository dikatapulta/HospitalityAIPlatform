"""Упрощённый вид Word и Excel (spec 0077 §5.2, #1911): что показано, что названо непоказанным
и чем кончается злой файл. Главное: ничего из файла не пропадает молча.

Числа Excel — `tests/test_office_numbers.py`; окно — `tests/browser/test_memo_file_office.py`.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterable
from typing import Any

import pytest
from PIL import Image

from hospitality.platform import file_sandbox, office_parts, office_view
from hospitality.platform.file_content import FilePurpose, prepare_upload
from hospitality.platform.file_sandbox import SandboxFailedError, read_office_isolated
from hospitality.platform.office_view import (
    Block,
    Frame,
    GapKind,
    GridCell,
    OfficeError,
    OfficeProblem,
    Paragraph,
    Table,
    read_answer,
    read_office,
    write_answer,
)
from tests import office_files as office
from tests.office_files import docx, paragraph, run, xlsx
from tests.test_file_content import make_png

_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600


def _blocks(body: str, **parts: Any) -> list[Block]:
    return read_office(docx(body, **parts)).document.blocks


def _lines(blocks: Iterable[Block]) -> list[str]:
    """Текст блоков: пункт — с номером, рамка — с названием, ячейки — через «|»."""
    lines: list[str] = []
    for block in blocks:
        if isinstance(block, Paragraph):
            words = "".join(piece.text for piece in block.runs)
            lines.append(f"{block.marker} {words}".strip())
        elif isinstance(block, Frame):
            lines += [f"[{block.title}]", *_lines(block.blocks)]
        else:
            for row in block.rows:
                lines.append("|".join(" ".join(_lines(cell.blocks)) for cell in row))
    return lines


def _problem(data: bytes) -> OfficeProblem:
    with pytest.raises(OfficeError) as caught:
        read_office(data)
    return caught.value.problem


def _cells(row: Any) -> list[str]:
    return [cell.text if isinstance(cell, GridCell) else cell for cell in row.cells]


# --- Word ---------------------------------------------------------------------


def test_letter_shows_everything_in_order() -> None:
    shown = read_office(office.letter())
    assert _lines(shown.document.blocks) == [
        "[Верхний колонтитул]",
        "ТОО «Пример»",
        "1. Предложение",
        "Просим срочно согласовать",
        "1.1. Состав",
        "1. доставка",
        "а) подъём",
        "2. сборка",
        "1.2. Цены",
        "Позиция|Условия",
        "Стол|Цена|120 000 ₸",
        "Срок|10 дней",
        "",  # логотип
        "Срок оплаты: 530 дней1",
        "[Надпись]",
        "Действует до 31 января",
        "[Сноски]",
        "1 банковских",
        "[Нижний колонтитул]",
        "Страница предложения",
    ]
    assert {gap.kind: gap.count for gap in shown.document.gaps} == {
        GapKind.CHANGES: 2,
        GapKind.COMMENT: 1,
        GapKind.HIDDEN_TEXT: 1,
        GapKind.TEXT_BOX: 1,  # Word пишет надпись дважды — новым способом и запасным
        GapKind.CHART: 1,
    }
    assert "секрет" not in str(shown.document)
    [logo] = shown.images
    assert Image.open(io.BytesIO(logo)).format == "WEBP"
    [with_logo] = [
        block
        for block in shown.document.blocks
        if isinstance(block, Paragraph) and any(piece.image == 0 for piece in block.runs)
    ]
    assert with_logo.runs[0].width == 120


def test_letter_keeps_looks_changes_and_merged_cells() -> None:
    blocks = read_office(office.letter()).document.blocks
    paragraphs = [block for block in blocks if isinstance(block, Paragraph)]
    title, greeting = paragraphs[0], paragraphs[1]
    assert (title.level, title.runs[0].bold) == (1, True)
    looks = [(piece.text, piece.bold, piece.italic) for piece in greeting.runs]
    assert looks == [
        ("Просим ", False, False),
        ("срочно", True, False),
        (" согласовать", False, True),
    ]
    [term] = [line for line in paragraphs if line.runs and line.runs[0].text == "Срок оплаты: "]
    assert [(piece.text, piece.change) for piece in term.runs[1:3]] == [("5", "del"), ("30", "ins")]
    assert term.runs[-1].sup
    [table] = [block for block in blocks if isinstance(block, Table)]
    assert [[(cell.cols, cell.rows) for cell in row] for row in table.rows] == [
        [(1, 1), (2, 1)],
        [(1, 2), (1, 1), (1, 1)],
        [(1, 1), (1, 1)],
    ]


def test_list_numbers_follow_word() -> None:
    """Списки 1 и 3 — одно описание: счёт общий, у третьего — своё начало; буквы после «я» —
    «аа»; отключённый список номера не даёт."""
    parts = {"word/styles.xml": office.STYLES, "word/numbering.xml": office.NUMBERING}
    places = [
        (1, 0),
        (1, 1),
        (1, 1),
        (1, 0),
        (1, 1),
        (1, 2),
        (3, 0),
        (3, 0),
        (1, 0),
        (4, 0),
        (4, 0),
    ]
    body = "".join(paragraph("п", listed=place) for place in places)
    markers = [b.marker for b in _blocks(body, parts=parts) if isinstance(b, Paragraph)]
    assert markers == ["1.", "а)", "б)", "2.", "а)", "•", "5.", "6.", "7.", "I.", "II."]

    body = "".join(paragraph("п", listed=(1, 1)) for _ in range(30))
    letters = [b.marker for b in _blocks(body, parts=parts) if isinstance(b, Paragraph)]
    assert letters[7:10] == ["з)", "и)", "к)"] and letters[27:] == ["ю)", "я)", "аа)"]

    off = paragraph("без номера", style="H1").replace(
        "</w:pPr>", '<w:numPr><w:numId w:val="0"/></w:numPr></w:pPr>'
    )
    [plain] = _blocks(off, parts=parts)
    assert isinstance(plain, Paragraph) and plain.marker == "" and plain.level == 1


def test_unknown_wrappers_do_not_swallow_the_text() -> None:
    """Элементы управления, поля, ссылки и незнакомые обёртки разбираются насквозь."""
    body = (
        f"<w:sdt><w:sdtPr><w:alias/></w:sdtPr><w:sdtContent>{paragraph('форма')}</w:sdtContent>"
        f"</w:sdt><w:future>{paragraph('новое')}</w:future>"
        + paragraph(f'<w:hyperlink r:id="x">{run("ссылка")}</w:hyperlink>')
        + paragraph(f'<w:fldSimple w:instr=" DATE ">{run("29.12")}</w:fldSimple>')
        + paragraph(
            '<w:r><w:fldChar w:fldCharType="begin"/><w:instrText>PAGE</w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>' + run("7")
        )
        + paragraph('<w:r><w:fldChar><w:ffData><w:checkBox><w:default w:val="1"/></w:checkBox>'
                    "</w:ffData></w:fldChar></w:r>" + run(" согласен"))
        + paragraph('<w:r><w:sym w:font="Wingdings" w:char="F0FC"/><w:sym w:char="F001"/></w:r>')
        + paragraph("<m:oMath><m:r><m:t>a+b</m:t></m:r></m:oMath>")
    )  # fmt: skip
    shown = read_office(docx(body)).document
    assert _lines(shown.blocks) == [
        "форма", "новое", "ссылка", "29.12", "7", "☒ согласен", "✓▯", "a+b",
    ]  # fmt: skip
    assert {gap.kind for gap in shown.gaps} == {GapKind.SYMBOL, GapKind.EQUATION}


def test_picture_that_cannot_be_shown_is_named_in_place() -> None:
    """WMF, пропавшая часть и бомба в пикселях — слова на месте картинки и строка в списке."""
    bomb = io.BytesIO()
    Image.new("1", (8000, 8000)).save(bomb, format="PNG")
    shown = read_office(
        docx(
            paragraph(office.picture("a") + office.picture("b") + office.picture("c")),
            links=[("a", "image", "media/a.wmf"), ("b", "image", "media/b.png"),
                   ("c", "image", "media/c.png")],
            parts={"word/media/a.wmf": b"\xd7\xcd\xc6\x9a", "word/media/c.png": bomb.getvalue()},
        )
    )  # fmt: skip
    [line] = shown.document.blocks
    assert isinstance(line, Paragraph) and all(piece.note for piece in line.runs)
    assert [(gap.kind, gap.count) for gap in shown.document.gaps] == [(GapKind.PICTURE, 3)]
    assert shown.images == ()


def test_ink_drawing_is_shown_by_its_spare_picture() -> None:
    """Рисунок пером, в том числе подпись от руки: новый способ не читается — берётся запасной."""
    ink = '<w:drawing><wp:inline><w14:contentPart r:id="ink"/></wp:inline></w:drawing>'
    spare = office.picture("logo").removeprefix("<w:r>").removesuffix("</w:r>")
    body = paragraph(
        '<w:r xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml">'
        f'<mc:AlternateContent><mc:Choice Requires="wpi">{ink}</mc:Choice>'
        f"<mc:Fallback>{spare}</mc:Fallback></mc:AlternateContent></w:r>"
    )
    links, parts = [("logo", "image", "media/logo.png")], {"word/media/logo.png": make_png((9, 9))}
    shown = read_office(docx(body, links=links, parts=parts))
    [line] = shown.document.blocks
    assert isinstance(line, Paragraph) and [piece.image for piece in line.runs] == [0]
    assert len(shown.images) == 1 and shown.document.gaps == []


def test_markup_in_the_text_stays_text() -> None:
    text = "&lt;script&gt;alert(1)&lt;/script&gt;"
    assert _lines(_blocks(paragraph(text))) == ["<script>alert(1)</script>"]


def test_headers_of_the_first_and_even_pages_need_their_switch() -> None:
    """Колонтитул первой страницы без «особого» Word не показывает — здесь его тоже нет."""
    section = '<w:sectPr><w:headerReference w:type="first" r:id="h"/>{}</w:sectPr>'
    parts = {"word/header1.xml": office.word_part("hdr", paragraph("Первая"))}
    links = [("h", "header", "header1.xml")]
    assert _blocks(section.format(""), links=links, parts=parts) == []
    shown = _blocks(section.format("<w:titlePg/>"), links=links, parts=parts)
    assert _lines(shown) == ["[Верхний колонтитул первой страницы]", "Первая"]


# --- Excel --------------------------------------------------------------------


def test_estimate_shows_values_as_excel_does() -> None:
    document = read_office(office.estimate()).document
    works, prices = document.sheets
    assert (works.name, works.columns, prices.name) == ("Смета", ["A", "B", "C", "E"], "Цены")
    assert [(row.number, _cells(row)) for row in works.rows] == [
        (1, ["Смета на ремонт номеров третьего этажа"]),
        (2, ["Работа", "Дата", "Сумма", "Доля"]),
        (3, ["Покраска", "31.12.2026", "1\u00a0250\u00a0000,50 ₸", "62,5%"]),
        (5, ["Плитка", "15.01.2027", "750\u00a0000,00 ₸", "37,5%"]),
        (6, ["Итого", "", "2\u00a0000\u00a0000,50 ₸", "не посчитано"]),
        (7, ["Оплата тремя частями"]),
    ]
    merged = works.rows[-1].cells[0]
    assert isinstance(merged, GridCell) and merged.cols == 4  # A7:E7 без скрытого D
    header, total = works.rows[1].cells[0], works.rows[4].cells[3]
    assert isinstance(header, GridCell) and header.bold
    assert isinstance(total, GridCell) and total.note
    assert _cells(prices.rows[0]) == ["Плитка, м²", "8\u00a0500,00 ₸"]
    assert [(gap.kind, gap.sheet, gap.detail) for gap in document.gaps] == [
        (GapKind.NO_RESULT, "Смета", "E6"),
        (GapKind.CHART, "Смета", ""),
        (GapKind.HIDDEN_ROWS, "Смета", "4"),
        (GapKind.HIDDEN_COLUMNS, "Смета", "D"),
        (GapKind.HIDDEN_SHEET, "", "«Расчёт»"),
    ]
    assert "900" not in str(works) and "Резерв" not in str(works)


def test_sparse_sheet_is_squeezed_and_big_one_is_refused() -> None:
    """Значения в углах листа не дают миллионов ячеек; лист больше потолка — отказ целиком."""
    corners = "<sheetData><row r='1'>{}</row><row r='1048576'>{}</row></sheetData>".format(
        office.text("A1", "начало"), office.text("XFD1048576", "конец")
    )
    [sheet] = read_office(xlsx({"Л": corners})).document.sheets
    assert sheet.columns == ["A", "B", "XFD"]
    assert [row.number for row in sheet.rows] == [1, 2, 1048576]

    line = "".join(f"<c r='{letter}{{0}}'><v>1</v></c>" for letter in "ABCDEFGHIJ")
    big = [f"<row r='{at}'>{line.format(at)}</row>" for at in range(1, 6101)]
    fits = xlsx({"Л": f"<sheetData>{''.join(big[:5900])}</sheetData>"})
    assert len(read_office(fits).document.sheets[0].rows) == 5900
    assert _problem(xlsx({"Л": f"<sheetData>{''.join(big)}</sheetData>"})) is OfficeProblem.TOO_BIG


def test_merged_area_keeps_its_value_when_the_first_column_is_hidden() -> None:
    """Excel показывает его в видимой части; значение под объединением не видно и там."""
    content = (
        '<cols><col min="1" max="1" hidden="1"/></cols>'
        + office.rows(
            office.text("A1", "Итог года") + office.text("B1", "под низом"),
            office.text("B2", "б") + office.text("C2", "в"),
        )
        + '<mergeCells><mergeCell ref="A1:C1"/></mergeCells>'
    )
    document = read_office(xlsx({"Л": content})).document
    [sheet] = document.sheets
    assert [_cells(row) for row in sheet.rows] == [["Итог года"], ["б", "в"]]
    assert [(gap.kind, gap.count) for gap in document.gaps] == [(GapKind.HIDDEN_VALUE, 1)]


def test_cell_kinds_and_what_excel_hides_by_format() -> None:
    cells = (
        '<c r="A1" t="b"><v>1</v></c><c r="B1" t="e"><v>#DIV/0!</v></c>'
        '<c r="C1" t="str"><f>""</f><v></v></c>'
        + office.value("D1", 5, office.INVISIBLE)
        + office.value("E1", 0, office.INVISIBLE)
        + office.value("F1", 1.5, office.FRACTION)
        + office.value("G1", 10, office.CURRENCY)
        + office.text("H1", "зря", office.STRUCK)
        + office.value("I1", 7.25, office.UNKNOWN)
    )
    document = read_office(xlsx({"Л": office.rows(cells)})).document
    [row] = document.sheets[0].rows
    shown = [text for text in _cells(row) if text]
    assert shown == ["ИСТИНА", "#ДЕЛ/0!", "1 1/2", "10,00 ₸", "зря", "7,25"]
    struck = row.cells[-2]
    assert isinstance(struck, GridCell) and struck.strike
    assert {gap.kind: gap.detail for gap in document.gaps} == {
        GapKind.NUMBER_FORMAT: "I1",
        GapKind.HIDDEN_VALUE: "D1",
    }


def test_book_counted_from_1904() -> None:
    content = office.rows(office.value("A1", 44925, office.DATE))
    book = xlsx({"Л": content}, settings='<workbookPr date1904="1"/>')
    assert _cells(read_office(book).document.sheets[0].rows[0]) == ["31.12.2026"]


# --- Не показать --------------------------------------------------------------


def test_reasons_instead_of_the_file() -> None:
    assert _problem(_OLE) is OfficeProblem.OLD_FORMAT
    assert _problem(_OLE + "EncryptedPackage".encode("utf-16-le")) is OfficeProblem.PASSWORD
    for broken in (b"", b"PK\x03\x04", office.letter()[:-200], office.pack({"a.txt": b"x"})):
        assert _problem(broken) is OfficeProblem.BROKEN


@pytest.mark.parametrize("wrap", [docx, lambda text: xlsx({"Л": text})], ids=["word", "excel"])
def test_hostile_markup_is_refused(wrap: Any) -> None:
    """DTD с сущностями и вложенность — отказ; до разбора сущностей дело не доходит."""
    part = "word/document.xml" if wrap is docx else "xl/worksheets/sheet1.xml"
    laughs = (
        '<!DOCTYPE x [<!ENTITY a "ха"><!ENTITY b "&a;&a;&a;&a;">]>'
        '<x xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">&b;</x>'
    )
    outside = '<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]><x>&a;</x>'
    for text in (laughs, outside):
        data = docx("", parts={part: text}) if wrap is docx else xlsx({"Л": ""}, parts={part: text})
        assert _problem(data) is OfficeProblem.BROKEN
    deep = office_parts.MAX_DEPTH + 1
    assert _problem(wrap("<n>" * deep + "</n>" * deep)) is OfficeProblem.BROKEN


def test_tables_nested_deeper_than_a_document_has() -> None:
    inner = paragraph("дно")
    for _ in range(20):
        inner = f"<w:tbl><w:tr>{office.cell(inner)}</w:tr></w:tbl>"
    assert _problem(docx(inner)) is OfficeProblem.BROKEN


def test_ceilings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Бомба, элементы без числа, текст и картинки сверх просмотра — «слишком большой»."""
    bomb = docx(paragraph("а"), parts={"word/styles.xml": office.STYLES + " " * 3_000_000})
    with monkeypatch.context() as patch:
        patch.setattr(office_parts, "READ_MAX_BYTES", 1_000_000)
        assert _problem(bomb) is OfficeProblem.TOO_BIG
    with monkeypatch.context() as patch:
        patch.setattr(office_parts, "MAX_ELEMENTS", 20)
        assert _problem(office.letter()) is OfficeProblem.TOO_BIG
    with monkeypatch.context() as patch:
        patch.setattr(office_view, "MAX_CHARS", 50)
        assert _problem(office.letter()) is OfficeProblem.TOO_BIG
        assert _problem(office.estimate()) is OfficeProblem.TOO_BIG
    with monkeypatch.context() as patch:
        patch.setattr("hospitality.platform.office_pictures.IMAGES_MAX_BYTES", 10)
        assert _problem(office.letter()) is OfficeProblem.TOO_BIG


def _long_markers() -> bytes:
    numbering = office.NUMBERING.replace('w:val="%1."', f'w:val="{"я" * 2_000}"', 1)
    body = paragraph("п", listed=(1, 0)) * 600
    return docx(body, parts={"word/numbering.xml": numbering})


def _long_sheet_name() -> bytes:
    lines = office.rows(office.value("A1", 1.5, office.UNKNOWN), office.text("A2", "б"), hidden=[2])
    return xlsx({"Л" * 400_000: lines})  # имя — у листа и у двух строк «не показано»


def _many_sheets() -> bytes:
    lines = "".join(f'<sheet name="{at}" r:id="rId1"/>' for at in range(300))
    return xlsx({"Л": ""}, settings=f"<sheets>{lines}</sheets>")


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(_long_markers, id="marker"),
        pytest.param(_long_sheet_name, id="sheet-name"),
    ],
)
async def test_repeated_words_are_counted(data: Callable[[], bytes]) -> None:
    """Слова, которые в файле лежат один раз, а в ответе повторяются, — в том же пределе."""
    prepare_upload(FilePurpose.MEMO_ATTACHMENT, data())
    assert _problem(data()) is OfficeProblem.TOO_BIG
    with pytest.raises(OfficeError) as caught:
        await read_office_isolated(data())
    assert caught.value.problem is OfficeProblem.TOO_BIG


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(docx("<w:tbl/>" * 300), id="tables"),
        pytest.param(
            docx(
                "<w:tbl>"
                + '<w:tr><w:trPr><w:gridBefore w:val="1"/></w:trPr></w:tr>' * 300
                + "</w:tbl>"
            ),
            id="row-indents",
        ),
        pytest.param(
            docx(paragraph("<w:r><w:pict>" + '<v:textpath string="а"/>' * 100 + "</w:pict></w:r>")),
            id="watermarks",
        ),
        pytest.param(_many_sheets(), id="sheets"),
    ],
)
def test_every_part_of_the_answer_is_counted(data: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    """Часть без текста — тоже часть: таблица, отступ строки, подложка, лист."""
    read_office(data)
    monkeypatch.setattr(office_view, "MAX_NODES", 250)
    assert _problem(data) is OfficeProblem.TOO_BIG


# --- Песочница ----------------------------------------------------------------


def test_answer_over_the_ceiling_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Последний рубеж: ребёнок сам не отдаёт больше, чем родитель примет."""
    shown = read_office(office.letter())
    header, body = write_answer(shown)
    assert read_answer(header["document"], header["images"], body) == shown
    monkeypatch.setattr(office_view, "ANSWER_MAX_BYTES", len(body))
    assert write_answer(shown) == (header, body)
    monkeypatch.setattr(office_view, "ANSWER_MAX_BYTES", len(body) - 1)
    with pytest.raises(OfficeError) as caught:
        write_answer(shown)
    assert caught.value.problem is OfficeProblem.TOO_BIG


async def test_child_process_gives_the_same_view() -> None:
    for data in (office.letter(), office.estimate()):
        prepare_upload(FilePurpose.MEMO_ATTACHMENT, data)  # образец проходит приём
        assert await read_office_isolated(data) == read_office(data)
    with pytest.raises(OfficeError) as caught:
        await read_office_isolated(_OLE)
    assert caught.value.problem is OfficeProblem.OLD_FORMAT


async def test_timeout_and_killed_child_are_verdicts_but_dead_sandbox_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def silent(operation: str, data: bytes) -> None:
        return None

    async def killed(operation: str, data: bytes) -> tuple[dict[str, Any], bytes]:
        if data:
            raise SandboxFailedError("killed")
        return {"text_state": "failed"}, b""

    async def dead(operation: str, data: bytes) -> None:
        raise SandboxFailedError("no interpreter")

    for child in (silent, killed):
        monkeypatch.setattr(file_sandbox, "_run_child", child)
        with pytest.raises(OfficeError) as caught:
            await read_office_isolated(b"x")
        assert caught.value.problem is OfficeProblem.TOO_BIG
    monkeypatch.setattr(file_sandbox, "_run_child", dead)
    with pytest.raises(SandboxFailedError):
        await read_office_isolated(b"x")


@pytest.mark.parametrize(
    ("size", "images", "body"),
    [
        (None, [], b"{}"),
        (2, None, b"{}"),
        (2, [], b"{}"),  # нет вида документа
        (15, [], b'{"kind":"word"}extra'),
        (15, [4], b'{"kind":"word"}\x89PNG'),
        (15, [99], b'{"kind":"word"}RIFF0000WEBP'),
        (28, [], b'{"kind":"word","script":"x"}'),
        (15, [1] * 101, b'{"kind":"word"}'),
    ],
)
def test_parent_does_not_trust_the_answer(size: Any, images: Any, body: bytes) -> None:
    with pytest.raises(ValueError):
        read_answer(size, images, body)
