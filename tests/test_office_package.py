"""Пакет Word и Excel: макросы, встроенные объекты и внешние связи (spec 0047 §4, sec#62).

Образцы — с набором частей, который сохраняют Word и Excel (`[Content_Types].xml` с
пространством имён, `_rels/.rels`, стили, тема, свойства документа, гиперссылки в связях
части), а не два файла в zip: проверка обязана принять обычный КП и счёт целиком. Отказ —
по образцу на каждый случай, через `prepare_upload` и ребёнка песочницы.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Sequence

import pytest

from hospitality.platform import office_package
from hospitality.platform.file_content import (
    DOCX_CONTENT_TYPE,
    XLSX_CONTENT_TYPE,
    FilePurpose,
    FileRejectedError,
    RejectReason,
    prepare_upload,
)
from hospitality.platform.file_rejections import rejection_error
from hospitality.platform.file_sandbox import prepare_upload_isolated

_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
_PR = "http://schemas.openxmlformats.org/package/2006/relationships"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_MS = "http://schemas.microsoft.com/office/2006/relationships"
_OD = "application/vnd.openxmlformats-officedocument"
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_LINKS = ("https://example.kz/price", "mailto:sales@example.kz")

# (тип связи, цель, внешняя ли)
Rel = tuple[str, str, bool]


_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
Pairs = Sequence[tuple[str, str]]


def _types(overrides: Pairs, defaults: Pairs = ()) -> bytes:
    base = [("rels", "application/vnd.openxmlformats-package.relationships+xml")]
    base += [("xml", "application/xml"), ("png", "image/png"), *defaults]
    rows = "".join(f'<Default Extension="{ext}" ContentType="{ct}"/>' for ext, ct in base)
    rows += "".join(f'<Override PartName="{name}" ContentType="{ct}"/>' for name, ct in overrides)
    return f'{_XML}<Types xmlns="{_CT}">{rows}</Types>'.encode()


def _rels(rels: Sequence[Rel]) -> bytes:
    rows = "".join(
        f'<Relationship Id="rId{n}" Type="{kind}" Target="{target}"'
        + (' TargetMode="External"' if external else "")
        + "/>"
        for n, (kind, target, external) in enumerate(rels, start=1)
    )
    return f'{_XML}<Relationships xmlns="{_PR}">{rows}</Relationships>'.encode()


def _zip(parts: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return out.getvalue()


def _package_rels(main: str) -> bytes:
    return _rels(
        [
            (f"{_R}/officeDocument", main, False),
            (f"{_PR}/metadata/core-properties", "docProps/core.xml", False),
            (f"{_R}/extended-properties", "docProps/app.xml", False),
        ]
    )


_PROPS = {
    "docProps/core.xml": b'<?xml version="1.0"?><cp:coreProperties xmlns:cp="x"/>',
    "docProps/app.xml": b'<?xml version="1.0"?><Properties xmlns="x"><Application>'
    b"Microsoft Office Word</Application></Properties>",
}
_PROPS_TYPES = [
    ("/docProps/core.xml", "application/vnd.openxmlformats-package.core-properties+xml"),
    ("/docProps/app.xml", f"{_OD}.extended-properties+xml"),
]


def word_document(
    *,
    rels: Sequence[Rel] = (),
    types: Pairs = (),
    defaults: Pairs = (),
    parts: dict[str, bytes] | None = None,
) -> bytes:
    """КП в Word: стили, настройки, тема, шрифты, гиперссылки https и mailto."""
    links = "".join(
        f'<w:p><w:hyperlink r:id="rId{n}"><w:r><w:t>{target}</w:t></w:r></w:hyperlink></w:p>'
        for n, target in enumerate(_LINKS, start=6)
    )
    text = "<w:p><w:r><w:t>КП: мебель</w:t></w:r></w:p>"
    body = f'{_XML}<w:document xmlns:w="{_W}" xmlns:r="{_R}">'
    body += f"<w:body>{text}{links}</w:body></w:document>"
    main_rels: list[Rel] = [
        (f"{_R}/styles", "styles.xml", False),
        (f"{_R}/settings", "settings.xml", False),
        (f"{_R}/webSettings", "webSettings.xml", False),
        (f"{_R}/fontTable", "fontTable.xml", False),
        (f"{_R}/theme", "theme/theme1.xml", False),
        *[(f"{_R}/hyperlink", target, True) for target in _LINKS],
        *rels,
    ]
    names = ("styles", "settings", "webSettings", "fontTable")
    overrides = [("/word/document.xml", f"{_OD}.wordprocessingml.document.main+xml")]
    overrides += [(f"/word/{name}.xml", f"{_OD}.wordprocessingml.{name}+xml") for name in names]
    overrides += [("/word/theme/theme1.xml", f"{_OD}.theme+xml"), *_PROPS_TYPES, *types]
    return _zip(
        {
            "[Content_Types].xml": _types(overrides, defaults),
            "_rels/.rels": _package_rels("word/document.xml"),
            "word/document.xml": body.encode(),
            **{f"word/{name}.xml": f'<w:{name} xmlns:w="{_W}"/>'.encode() for name in names},
            "word/theme/theme1.xml": b'<a:theme xmlns:a="x" name="Office"/>',
            "word/_rels/document.xml.rels": _rels(main_rels),
            **_PROPS,
            **(parts or {}),
        }
    )


def excel_book(
    *,
    sheet_rels: Sequence[Rel] = (),
    book_rels: Sequence[Rel] = (),
    types: Pairs = (),
    parts: dict[str, bytes] | None = None,
) -> bytes:
    """Счёт в Excel: лист, общие строки, стили, тема, гиперссылки https и mailto на листе."""
    links = "".join(f'<hyperlink ref="A{n}" r:id="rId{n}"/>' for n in range(1, len(_LINKS) + 1))
    sheet = (
        f'{_XML}<worksheet xmlns="x" xmlns:r="{_R}"><sheetData/>'
        f"<hyperlinks>{links}</hyperlinks></worksheet>"
    )
    overrides = [
        ("/xl/workbook.xml", f"{_OD}.spreadsheetml.sheet.main+xml"),
        ("/xl/worksheets/sheet1.xml", f"{_OD}.spreadsheetml.worksheet+xml"),
        ("/xl/sharedStrings.xml", f"{_OD}.spreadsheetml.sharedStrings+xml"),
        ("/xl/styles.xml", f"{_OD}.spreadsheetml.styles+xml"),
        ("/xl/theme/theme1.xml", f"{_OD}.theme+xml"),
        *_PROPS_TYPES,
        *types,
    ]
    workbook_rels: list[Rel] = [
        (f"{_R}/worksheet", "worksheets/sheet1.xml", False),
        (f"{_R}/theme", "theme/theme1.xml", False),
        (f"{_R}/styles", "styles.xml", False),
        (f"{_R}/sharedStrings", "sharedStrings.xml", False),
        *book_rels,
    ]
    return _zip(
        {
            "[Content_Types].xml": _types(overrides),
            "_rels/.rels": _package_rels("xl/workbook.xml"),
            "xl/workbook.xml": b'<?xml version="1.0"?><workbook xmlns="x"><sheets/></workbook>',
            "xl/_rels/workbook.xml.rels": _rels(workbook_rels),
            "xl/worksheets/sheet1.xml": sheet.encode(),
            "xl/worksheets/_rels/sheet1.xml.rels": _rels(
                [*[(f"{_R}/hyperlink", target, True) for target in _LINKS], *sheet_rels]
            ),
            "xl/sharedStrings.xml": b'<?xml version="1.0"?><sst xmlns="x"/>',
            "xl/styles.xml": b'<?xml version="1.0"?><styleSheet xmlns="x"/>',
            "xl/theme/theme1.xml": b'<a:theme xmlns:a="x" name="Office"/>',
            **_PROPS,
            **(parts or {}),
        }
    )


def _chart_with_book(book: bytes) -> bytes:
    """Документ с диаграммой: данные диаграммы — встроенная книга Excel (тип связи package)."""
    return word_document(
        rels=[(f"{_R}/chart", "charts/chart1.xml", False)],
        types=[("/word/charts/chart1.xml", f"{_OD}.drawingml.chart+xml")],
        defaults=[("xlsx", XLSX_CONTENT_TYPE)],
        parts={
            "word/charts/chart1.xml": b'<?xml version="1.0"?><c:chartSpace xmlns:c="x"/>',
            "word/charts/_rels/chart1.xml.rels": _rels(
                [(f"{_R}/package", "../embeddings/Microsoft_Excel_Worksheet.xlsx", False)]
            ),
            "word/embeddings/Microsoft_Excel_Worksheet.xlsx": book,
        },
    )


def _reason(data: bytes) -> RejectReason:
    with pytest.raises(FileRejectedError) as caught:
        prepare_upload(FilePurpose.MEMO_ATTACHMENT, data)
    return caught.value.reason


def test_ordinary_word_and_excel_with_web_and_mail_links_are_accepted() -> None:
    word, book = word_document(), excel_book()
    # Только назначения выпуска `pilot-rc7.1`: починка едет и поверх него (sec#62).
    for data, content_type in ((word, DOCX_CONTENT_TYPE), (book, XLSX_CONTENT_TYPE)):
        prepared = prepare_upload(FilePurpose.MEMO_ATTACHMENT, data)
        assert (prepared.data, prepared.content_type) == (data, content_type)
    assert prepare_upload(FilePurpose.GUEST_DOCUMENT, word).data == word


def test_chart_workbook_is_checked_one_level_down() -> None:
    clean = _chart_with_book(excel_book())
    assert prepare_upload(FilePurpose.MEMO_ATTACHMENT, clean).data == clean

    with_macros = excel_book(
        book_rels=[(f"{_MS}/vbaProject", "macros.dat", False)], parts={"xl/macros.dat": b"\xd0\xcf"}
    )
    assert _reason(_chart_with_book(with_macros)) is RejectReason.MACROS
    nested = _chart_with_book(_chart_with_book(excel_book()))
    assert _reason(nested) is RejectReason.EXTERNAL_CONTENT
    assert _reason(_chart_with_book(b"MZ\x90\x00 not a package")) is RejectReason.EXTERNAL_CONTENT


_VBA_TYPE = "application/vnd.ms-office.vbaProject"


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            word_document(types=[("/word/macros.dat", _VBA_TYPE)], parts={"word/macros.dat": b"x"}),
            id="vba-by-content-type",
        ),
        pytest.param(
            word_document(
                rels=[(f"{_MS}/vbaProject", "macros.dat", False)], parts={"word/macros.dat": b"x"}
            ),
            id="vba-by-relationship",
        ),
        pytest.param(
            word_document(defaults=[("dat", _VBA_TYPE)], parts={"word/macros.dat": b"x"}),
            id="vba-by-default-type",
        ),
        pytest.param(
            excel_book(types=[("/xl/sheet2.xml", "application/vnd.ms-excel.macrosheet+xml")]),
            id="excel4-macro-sheet",
        ),
        pytest.param(
            word_document(
                types=[("/word/x.xml", "application/vnd.ms-word.document.&#109;acroEnabled+xml")]
            ),
            id="entity-encoded-macro-enabled",
        ),
    ],
)
def test_macros_under_any_name_are_rejected(data: bytes) -> None:
    assert _reason(data) is RejectReason.MACROS


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            word_document(
                rels=[(f"{_R}/control", "activeX/activeX1.xml", False)],
                types=[("/word/activeX/activeX1.xml", "application/vnd.ms-office.activeX+xml")],
                parts={"word/activeX/activeX1.xml": b"<ax/>"},
            ),
            id="activex-by-content-type",
        ),
        pytest.param(
            word_document(rels=[(f"{_MS}/activeXControlBinary", "activeX/a.bin", False)]),
            id="activex-by-relationship",
        ),
        pytest.param(
            word_document(
                rels=[(f"{_R}/oleObject", "embeddings/oleObject1.bin", False)],
                defaults=[("bin", f"{_OD}.oleObject")],
                parts={"word/embeddings/oleObject1.bin": b"\xd0\xcf\x11\xe0"},
            ),
            id="ole-object",
        ),
        pytest.param(
            word_document(parts={"word/embeddings/package.exe": b"MZ"}), id="unknown-embedding"
        ),
        pytest.param(
            excel_book(
                book_rels=[(f"{_R}/externalLink", "externalLinks/e1.xml", False)],
                types=[("/xl/externalLinks/e1.xml", f"{_OD}.spreadsheetml.externalLink+xml")],
                parts={"xl/externalLinks/e1.xml": b"<externalLink><ddeLink/></externalLink>"},
            ),
            id="dde-external-link",
        ),
        pytest.param(
            excel_book(
                parts={
                    "xl/externalLinks/_rels/externalLink1.xml.rels": _rels(
                        [(f"{_R}/externalLinkPath", "file:///C:/Отчёты/книга.xlsx", True)]
                    )
                }
            ),
            id="external-workbook",
        ),
        pytest.param(
            excel_book(types=[("/xl/connections.xml", f"{_OD}.spreadsheetml.connections+xml")]),
            id="data-connection",
        ),
        pytest.param(
            word_document(
                parts={
                    "word/_rels/settings.xml.rels": _rels(
                        [(f"{_R}/attachedTemplate", "file:///C:/Шаблоны/КП.dotm", True)]
                    )
                }
            ),
            id="attached-template",
        ),
        pytest.param(
            word_document(
                rels=[(f"{_R}/aFChunk", "afchunk.rtf", False)],
                defaults=[("rtf", "application/rtf")],
                parts={
                    "word/afchunk.rtf": rb"{\rtf1 {\object\objemb {\*\objclass Package}"
                    rb"{\*\objdata 0105000002000000}}}"
                },
            ),
            id="alt-chunk",
        ),
        pytest.param(
            word_document(rels=[(f"{_R}/image", "https://example.kz/logo.png", True)]),
            id="linked-image",
        ),
        pytest.param(
            word_document(rels=[(f"{_R}/image", "\\\\fileserver\\share\\logo.png", False)]),
            id="unc-target-without-mode",
        ),
        pytest.param(
            word_document(rels=[(f"{_R}/hyperlink", "file:///C:/Windows/notepad.exe", True)]),
            id="file-hyperlink",
        ),
        pytest.param(
            excel_book(sheet_rels=[(f"{_R}/hyperlink", "\\\\fileserver\\share\\x.xlsx", True)]),
            id="unc-hyperlink",
        ),
        pytest.param(
            word_document(rels=[(f"{_R}/hyperlink", "java\tscript:alert(1)", True)]),
            id="script-hyperlink",
        ),
    ],
)
def test_embedded_objects_and_external_links_are_rejected(data: bytes) -> None:
    assert _reason(data) is RejectReason.EXTERNAL_CONTENT


def test_markup_with_dtd_or_over_the_ceiling_is_not_an_office_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    laughs = (
        b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;">]>'
        b'<Relationships xmlns="' + _PR.encode() + b'">&b;</Relationships>'
    )
    with_dtd = word_document(parts={"word/_rels/settings.xml.rels": laughs})
    assert _reason(with_dtd) is RejectReason.UNSUPPORTED_TYPE

    padding = "<!-- " + "x" * office_package.XML_PART_MAX_BYTES + " -->"
    oversized = _rels([]).replace(b"<Relationships", padding.encode() + b"<Relationships")
    assert _reason(word_document(parts={"word/_rels/settings.xml.rels": oversized})) is (
        RejectReason.UNSUPPORTED_TYPE
    )

    twin = word_document(parts={"WORD/DOCUMENT.XML": b"<w:document/>"})
    assert _reason(twin) is RejectReason.UNSUPPORTED_TYPE

    monkeypatch.setattr(office_package, "MAX_PARTS", 10)
    assert _reason(word_document()) is RejectReason.UNSUPPORTED_TYPE


def test_external_content_rejection_text_and_code() -> None:
    memo = rejection_error(FilePurpose.MEMO_ATTACHMENT, RejectReason.EXTERNAL_CONTENT)
    guest = rejection_error(FilePurpose.GUEST_DOCUMENT, RejectReason.EXTERNAL_CONTENT)

    assert (memo.code, memo.status_code, guest.code) == ("ERR-FILES-003", 415, "ERR-FILES-003")
    assert memo.message == (
        "В файле есть внешние ссылки или встроенные объекты — такой принять нельзя. "
        "Сохраните его как PDF и прикрепите снова."
    )
    assert "Сохраните его как PDF" in guest.message


async def test_sandbox_relays_external_content_rejection() -> None:
    linked = word_document(rels=[(f"{_R}/attachedTemplate", "file:///C:/x.dotm", True)])

    with pytest.raises(FileRejectedError) as caught:
        await prepare_upload_isolated(FilePurpose.MEMO_ATTACHMENT, linked)

    assert caught.value.reason is RejectReason.EXTERNAL_CONTENT
