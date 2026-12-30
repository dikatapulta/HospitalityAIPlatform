"""Образцы Word и Excel для просмотра вложений записки (spec 0077 §5.2, #1911).

Собираются из XML, как их пишут сами Word и Excel, и проходят приём файлов (`prepare_upload`).
Все данные выдуманы. `letter()` и `estimate()` — «настоящие» файлы: их же показывают тесты
кабинета и браузера.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Mapping, Sequence

from tests.test_file_content import make_png

_OOXML = "http://schemas.openxmlformats.org"
_REL = f"{_OOXML}/officeDocument/2006/relationships"
_CT = "application/vnd.openxmlformats-officedocument"
_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_WORD_NS = (
    f'xmlns:w="{_OOXML}/wordprocessingml/2006/main" xmlns:r="{_REL}" '
    f'xmlns:a="{_OOXML}/drawingml/2006/main" xmlns:pic="{_OOXML}/drawingml/2006/picture" '
    f'xmlns:wp="{_OOXML}/drawingml/2006/wordprocessingDrawing" '
    f'xmlns:c="{_OOXML}/drawingml/2006/chart" xmlns:m="{_OOXML}/officeDocument/2006/math" '
    f'xmlns:mc="{_OOXML}/markup-compatibility/2006" xmlns:v="urn:schemas-microsoft-com:vml" '
    'xmlns:o="urn:schemas-microsoft-com:office:office" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
)
_EXCEL_NS = f'xmlns="{_OOXML}/spreadsheetml/2006/main" xmlns:r="{_REL}"'
EMU = 9525  # точек экрана — в единицы Office
# (id связи, вид связи, цель)
Links = Sequence[tuple[str, str, str]]


def pack(parts: Mapping[str, str | bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return out.getvalue()


def _rels(links: Links) -> str:
    rows = "".join(
        f'<Relationship Id="{link_id}" Type="{_REL}/{kind}" Target="{target}"'
        + (' TargetMode="External"' if target.startswith("http") else "")
        + "/>"
        for link_id, kind, target in links
    )
    return (
        f'{_XML}<Relationships xmlns="{_OOXML}/package/2006/relationships">{rows}</Relationships>'
    )


def _types(overrides: Mapping[str, str]) -> str:
    rows = "".join(
        f'<Override PartName="/{name}" ContentType="{_CT}.{kind}+xml"/>'
        for name, kind in overrides.items()
    )
    return (
        f'{_XML}<Types xmlns="{_OOXML}/package/2006/content-types"><Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Default Extension="png" ContentType="image/png"/>{rows}</Types>'
    )


# --- Word ---------------------------------------------------------------------


def run(text: str, properties: str = "") -> str:
    return f'<w:r><w:rPr>{properties}</w:rPr><w:t xml:space="preserve">{text}</w:t></w:r>'


def paragraph(content: str, *, style: str = "", listed: tuple[int, int] | None = None) -> str:
    """Абзац; `listed` — номер списка и уровень с нуля."""
    look = f'<w:pStyle w:val="{style}"/>' if style else ""
    if listed:
        look += f'<w:numPr><w:ilvl w:val="{listed[1]}"/><w:numId w:val="{listed[0]}"/></w:numPr>'
    body = content if content.startswith("<") else run(content)
    return f"<w:p><w:pPr>{look}</w:pPr>{body}</w:p>"


def word_part(tag: str, content: str) -> str:
    return f"{_XML}<w:{tag} {_WORD_NS}>{content}</w:{tag}>"


def docx(body: str, *, links: Links = (), parts: Mapping[str, str | bytes] | None = None) -> bytes:
    """Документ: `body` — содержимое `w:body`; стили и списки — если они есть в `parts`."""
    parts = dict(parts or {})
    named = [("rIdS", "styles", "styles.xml"), ("rIdN", "numbering", "numbering.xml")]
    present = [link for link in named if f"word/{link[2]}" in parts]
    overrides = {"word/document.xml": "wordprocessingml.document.main"}
    overrides |= {f"word/{link[2]}": f"wordprocessingml.{link[1]}" for link in present}
    overrides |= {
        f"word/{target}": f"wordprocessingml.{kind}"
        for _, kind, target in links
        if kind in {"header", "footer", "footnotes", "comments"}
    }
    return pack(
        {
            "[Content_Types].xml": _types(overrides),
            "_rels/.rels": _rels([("rId1", "officeDocument", "word/document.xml")]),
            "word/document.xml": word_part("document", f"<w:body>{body}</w:body>"),
            "word/_rels/document.xml.rels": _rels([*present, *links]),
            **parts,
        }
    )


STYLES = word_part(
    "styles",
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
    '</w:style><w:style w:type="paragraph" w:styleId="H1"><w:name w:val="heading 1"/>'
    '<w:basedOn w:val="Normal"/><w:pPr><w:numPr><w:numId w:val="2"/></w:numPr>'
    '<w:outlineLvl w:val="0"/></w:pPr><w:rPr><w:b/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="H2"><w:name w:val="heading 2"/>'
    '<w:basedOn w:val="H1"/><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="2"/></w:numPr>'
    '<w:outlineLvl w:val="1"/></w:pPr>'
    '<w:rPr><w:b w:val="0"/></w:rPr></w:style>'
    '<w:style w:type="character" w:styleId="Strong"><w:name w:val="Strong"/><w:rPr><w:b/></w:rPr>'
    "</w:style>",
)


def _level(at: int, form: str, text: str, extra: str = "") -> str:
    return (
        f'<w:lvl w:ilvl="{at}"><w:start w:val="1"/><w:numFmt w:val="{form}"/>{extra}'
        f'<w:lvlText w:val="{text}"/></w:lvl>'
    )


# Список 1 — «1.», «а)», «•»; 2 — заголовки «1.» и «1.1.» через стили H1 и H2;
# 3 — тот же, что 1, но со своим началом с пяти; 4 — римские.
NUMBERING = word_part(
    "numbering",
    '<w:abstractNum w:abstractNumId="0">'
    + _level(0, "decimal", "%1.")
    + _level(1, "russianLower", "%2)")
    + _level(2, "bullet", "\uf0b7")
    + '</w:abstractNum><w:abstractNum w:abstractNumId="1">'
    + _level(0, "decimal", "%1.", '<w:pStyle w:val="H1"/>')
    + _level(1, "decimal", "%1.%2.", '<w:pStyle w:val="H2"/>')
    + '</w:abstractNum><w:abstractNum w:abstractNumId="2">'
    + _level(0, "upperRoman", "%1.")
    + "</w:abstractNum>"
    '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
    '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
    '<w:num w:numId="3"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="0">'
    '<w:startOverride w:val="5"/></w:lvlOverride></w:num>'
    '<w:num w:numId="4"><w:abstractNumId w:val="2"/></w:num>',
)


def picture(link_id: str, width: int = 120) -> str:
    """Картинка в строке, шириной `width` точек экрана."""
    return (
        f'<w:r><w:drawing><wp:inline><wp:extent cx="{width * EMU}" cy="{40 * EMU}"/><a:graphic>'
        f'<a:graphicData uri="x"><pic:pic><pic:blipFill><a:blip r:embed="{link_id}"/>'
        "</pic:blipFill></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>"
    )


def text_box(text: str) -> str:
    """Надпись, как её пишет Word: новым способом и ещё раз — запасным."""
    inner = f"<w:txbxContent>{paragraph(text)}</w:txbxContent>"
    return (
        '<w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wp:anchor><a:graphic>'
        f'<a:graphicData uri="x"><wps:wsp><wps:txbx>{inner}</wps:txbx></wps:wsp></a:graphicData>'
        "</a:graphic></wp:anchor></w:drawing></mc:Choice><mc:Fallback><w:pict><v:shape>"
        f"<v:textbox>{inner}</v:textbox></v:shape></w:pict></mc:Fallback></mc:AlternateContent>"
        "</w:r>"
    )


def chart(link_id: str) -> str:
    return (
        '<w:r><w:drawing><wp:inline><a:graphic><a:graphicData uri="x">'
        f'<c:chart r:id="{link_id}"/></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>'
    )


def cell(content: str, properties: str = "") -> str:
    return f"<w:tc><w:tcPr>{properties}</w:tcPr>{content}</w:tc>"


def letter(extra: str = "") -> bytes:
    """Письмо поставщика: заголовки с номерами, список, таблица с объединениями, логотип,
    правки, надпись, диаграмма, примечание, скрытый текст, сноска и колонтитулы."""
    span, down, below = (
        '<w:gridSpan w:val="2"/>',
        '<w:vMerge w:val="restart"/>',
        "<w:vMerge/>",
    )
    table = (
        "<w:tbl><w:tr>"
        + cell(paragraph("Позиция"))
        + cell(paragraph("Условия"), span)
        + "</w:tr><w:tr>"
        + cell(paragraph("Стол"), down)
        + cell(paragraph("Цена"))
        + cell(paragraph("120 000 ₸"))
        + "</w:tr><w:tr>"
        + cell(paragraph(""), below)
        + cell(paragraph("Срок"))
        + cell(paragraph("10 дней"))
        + "</w:tr></w:tbl>"
    )
    body = "".join(
        (
            paragraph("Предложение", style="H1"),
            paragraph(run("Просим ") + run("срочно", "<w:b/>") + run(" согласовать", "<w:i/>")),
            paragraph("Состав", style="H2"),
            paragraph("доставка", listed=(1, 0)),
            paragraph("подъём", listed=(1, 1)),
            paragraph("сборка", listed=(1, 0)),
            paragraph("Цены", style="H2"),
            table,
            paragraph(picture("rIdLogo")),
            paragraph(
                run("Срок оплаты: ")
                + '<w:del w:id="1" w:author="А"><w:r><w:delText>5</w:delText></w:r></w:del>'
                + f'<w:ins w:id="2" w:author="А">{run("30")}</w:ins>'
                + run(" дней")
                + '<w:r><w:footnoteReference w:id="1"/></w:r>'
                + '<w:r><w:commentReference w:id="0"/></w:r>'
                + run("секрет", "<w:vanish/>")
            ),
            paragraph(text_box("Действует до 31 января")),
            paragraph(chart("rIdChart")),
            extra,
            '<w:sectPr><w:headerReference w:type="default" r:id="rIdH"/>'
            '<w:footerReference w:type="default" r:id="rIdF"/>'
            '<w:headerReference w:type="first" r:id="rIdF"/></w:sectPr>',
        )
    )
    return docx(
        body,
        links=[
            ("rIdLogo", "image", "media/logo.png"),
            ("rIdChart", "chart", "charts/chart1.xml"),
            ("rIdH", "header", "header1.xml"),
            ("rIdF", "footer", "footer1.xml"),
            ("rIdFN", "footnotes", "footnotes.xml"),
            ("rIdC", "comments", "comments.xml"),
        ],
        parts={
            "word/styles.xml": STYLES,
            "word/numbering.xml": NUMBERING,
            "word/media/logo.png": make_png((240, 80)),
            "word/charts/chart1.xml": f'<c:chartSpace xmlns:c="{_OOXML}/drawingml/2006/chart"/>',
            "word/header1.xml": word_part("hdr", paragraph("ТОО «Пример»")),
            "word/footer1.xml": word_part("ftr", paragraph("Страница предложения")),
            # Две служебные сноски — черта над сносками — Word пишет всегда.
            "word/footnotes.xml": word_part(
                "footnotes",
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p>'
                '</w:footnote><w:footnote w:type="continuationSeparator" w:id="0"><w:p><w:r>'
                "<w:continuationSeparator/></w:r></w:p></w:footnote>"
                f'<w:footnote w:id="1">{paragraph("банковских")}</w:footnote>',
            ),
            "word/comments.xml": word_part(
                "comments",
                f'<w:comment w:id="0" w:author="А">{paragraph("уточнить")}</w:comment>',
            ),
        },
    )


# --- Excel --------------------------------------------------------------------

# Стили ячеек по порядку: обычный, деньги, дата, процент, жирный, зачёркнутый, «невидимый»,
# дробь, своя валюта Excel, номер формата, которого нет и в ECMA-376.
_FORMATS = {
    164: "#,##0.00\\ &quot;₸&quot;",
    165: "dd.mm.yyyy",
    166: "0.0%",
    167: ";;;",
    168: "# ?/?",
}
BOOK_STYLES = (
    f"{_XML}<styleSheet {_EXCEL_NS}><numFmts>"
    + "".join(f'<numFmt numFmtId="{at}" formatCode="{code}"/>' for at, code in _FORMATS.items())
    + "</numFmts><fonts><font/><font><b/></font><font><strike/></font></fonts><cellXfs>"
    + "".join(
        f'<xf numFmtId="{code}" fontId="{font}"/>'
        for code, font in (
            (0, 0), (164, 0), (165, 0), (166, 0), (0, 1), (0, 2), (167, 0), (168, 0), (44, 0),
            (23, 0),
        )
    )
    + "</cellXfs></styleSheet>"
)  # fmt: skip
PLAIN, MONEY, DATE, PERCENT, BOLD, STRUCK, INVISIBLE, FRACTION, CURRENCY, UNKNOWN = range(10)


def text(at: str, value: str, style: int = PLAIN) -> str:
    return f'<c r="{at}" s="{style}" t="inlineStr"><is><t>{value}</t></is></c>'


def value(at: str, number: float | str, style: int = PLAIN, *, formula: str = "") -> str:
    code = f"<f>{formula}</f>" if formula else ""
    return f'<c r="{at}" s="{style}">{code}<v>{number}</v></c>'


def rows(*lines: str, hidden: Sequence[int] = ()) -> str:
    return (
        "<sheetData>"
        + "".join(
            f'<row r="{at}"{" hidden='1'" if at in hidden else ""}>{line}</row>'
            for at, line in enumerate(lines, start=1)
        )
        + "</sheetData>"
    )


def xlsx(
    sheets: Mapping[str, str],
    *,
    hidden: Sequence[str] = (),
    parts: Mapping[str, str | bytes] | None = None,
    settings: str = "",
    strings: Sequence[str] = (),
) -> bytes:
    """Книга: имя листа → содержимое `worksheet`; `hidden` — имена скрытых листов; `strings` —
    общие строки, каждая — содержимое `si` разметкой (`<t>…</t>` или куски `<r>`)."""
    names = list(sheets)
    overrides = {"xl/workbook.xml": "spreadsheetml.sheet.main", "xl/styles.xml": "x.styles"}
    overrides |= {
        f"xl/worksheets/sheet{at}.xml": "spreadsheetml.worksheet" for at in range(1, len(names) + 1)
    }
    listed = "".join(
        f'<sheet name="{name}" sheetId="{at}" r:id="rId{at}"'
        + (' state="hidden"' if name in hidden else "")
        + "/>"
        for at, name in enumerate(names, start=1)
    )
    links = [
        (f"rId{at}", "worksheet", f"worksheets/sheet{at}.xml") for at in range(1, len(names) + 1)
    ]
    shared: dict[str, str | bytes] = {}
    if strings:
        links.append(("rIdT", "sharedStrings", "sharedStrings.xml"))
        items = "".join(f"<si>{item}</si>" for item in strings)
        shared["xl/sharedStrings.xml"] = f"{_XML}<sst {_EXCEL_NS}>{items}</sst>"
    return pack(
        {
            "[Content_Types].xml": _types(overrides),
            "_rels/.rels": _rels([("rId1", "officeDocument", "xl/workbook.xml")]),
            "xl/workbook.xml": f"{_XML}<workbook {_EXCEL_NS}>{settings}<sheets>{listed}</sheets>"
            "</workbook>",
            "xl/_rels/workbook.xml.rels": _rels([*links, ("rIdS", "styles", "styles.xml")]),
            "xl/styles.xml": BOOK_STYLES,
            **{
                f"xl/worksheets/sheet{at}.xml": (
                    f"{_XML}<worksheet {_EXCEL_NS}>{content}</worksheet>"
                )
                for at, content in enumerate(sheets.values(), start=1)
            },
            **shared,
            **(parts or {}),
        }
    )


def estimate() -> bytes:
    """Смета: дата, деньги, процент, формула, объединение, скрытые строка и столбец, скрытый лист,
    диаграмма на листе."""
    works = (
        '<cols><col min="4" max="4" hidden="1" width="9"/></cols>'
        + rows(
            text("A1", "Смета на ремонт номеров третьего этажа"),
            text("A2", "Работа", BOLD) + text("B2", "Дата", BOLD) + text("C2", "Сумма", BOLD)
            + text("D2", "Себестоимость") + text("E2", "Доля", BOLD),
            text("A3", "Покраска") + value("B3", 46387, DATE) + value("C3", 1250000.5, MONEY)
            + value("D3", 900000) + value("E3", 0.625, PERCENT),
            text("A4", "Резерв") + value("C4", 50000, MONEY),
            text("A5", "Плитка") + value("B5", 46402, DATE) + value("C5", 750000, MONEY)
            + value("E5", 0.375, PERCENT),
            text("A6", "Итого", BOLD) + value("C6", 2000000.5, MONEY, formula="SUM(C3:C5)")
            + value("E6", "", PERCENT, formula="SUM(E3:E5)"),
            text("A7", "Оплата тремя частями"),
            hidden=(4,),
        )
        + '<mergeCells count="2"><mergeCell ref="A7:E7"/><mergeCell ref="A3:A3"/></mergeCells>'
        '<drawing r:id="rId1"/>'
    )  # fmt: skip
    prices = rows(text("A1", "Плитка, м²") + value("B1", 8500, MONEY))
    base = f"{_OOXML}/drawingml/2006"
    ns = f'xmlns:a="{base}/main" xmlns:c="{base}/chart" xmlns:xdr="{base}/spreadsheetDrawing"'
    drawing = (
        f"{_XML}<xdr:wsDr {ns}><xdr:twoCellAnchor>"
        '<xdr:graphicFrame><a:graphic><a:graphicData uri="x"><c:chart/></a:graphicData></a:graphic>'
        "</xdr:graphicFrame></xdr:twoCellAnchor></xdr:wsDr>"
    )
    return xlsx(
        {"Смета": works, "Цены": prices, "Расчёт": rows(value("A1", 1))},
        hidden=["Расчёт"],
        parts={
            "xl/worksheets/_rels/sheet1.xml.rels": _rels(
                [("rId1", "drawing", "../drawings/drawing1.xml")]
            ),
            "xl/drawings/drawing1.xml": drawing,
        },
    )


# Куски общей строки, как их пишет Excel: старая цена зачёркнута, новая — нет (#1926).
STRUCK_RUN = '<r><rPr><strike/><sz val="11"/><rFont val="Calibri"/></rPr><t>100 000</t></r>'
PLAIN_RUN = (
    '<r><rPr><sz val="11"/><rFont val="Calibri"/></rPr><t xml:space="preserve"> 120 000</t></r>'
)
_DRAWING_NS = (
    f'xmlns:xdr="{_OOXML}/drawingml/2006/spreadsheetDrawing" '
    f'xmlns:a="{_OOXML}/drawingml/2006/main" xmlns:r="{_REL}"'
)


def anchor(row: int, column: int, link_id: str, width: int = 0) -> str:
    """Картинка листа: угол — в ячейке `row`, `column` (с 0, как в файле), ширина — точек экрана."""
    size = f'<a:xfrm><a:off x="0" y="0"/><a:ext cx="{width * EMU}" cy="{EMU}"/></a:xfrm>'
    return (
        f"<xdr:twoCellAnchor><xdr:from><xdr:col>{column}</xdr:col><xdr:colOff>0</xdr:colOff>"
        f"<xdr:row>{row}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:pic><xdr:nvPicPr>"
        '<xdr:cNvPr id="2" name="Рисунок 1"/><xdr:cNvPicPr/></xdr:nvPicPr><xdr:blipFill>'
        f'<a:blip r:embed="{link_id}"/><a:stretch><a:fillRect/></a:stretch></xdr:blipFill>'
        f"<xdr:spPr>{size if width else ''}</xdr:spPr></xdr:pic><xdr:clientData/>"
        "</xdr:twoCellAnchor>"
    )


def sheet_pictures(anchors: str, media: Mapping[str, bytes]) -> bytes:
    """Сравнение цен: лист «Цены» — старая цена зачёркнута в A1, картинки `anchors` из `media`."""
    links = [(name, "image", f"../media/{name}") for name in media]
    content = rows('<c r="A1" t="s"><v>0</v></c>', text("A2", "Стул")) + '<drawing r:id="d"/>'
    return xlsx(
        {"Цены": content},
        strings=[STRUCK_RUN + PLAIN_RUN],
        parts={
            "xl/worksheets/_rels/sheet1.xml.rels": _rels(
                [("d", "drawing", "../drawings/drawing1.xml")]
            ),
            "xl/drawings/drawing1.xml": f"{_XML}<xdr:wsDr {_DRAWING_NS}>{anchors}</xdr:wsDr>",
            "xl/drawings/_rels/drawing1.xml.rels": _rels(links),
            **{f"xl/media/{name}": data for name, data in media.items()},
        },
    )
