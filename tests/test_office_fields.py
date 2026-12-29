"""Поля Word, которые тянут внешнее: DDE, INCLUDEPICTURE, INCLUDETEXT и родня (sec#63).

Поле живёт в тексте части, а не в связи пакета: сложное — `w:fldChar` begin/separate/end
с кодом в `w:instrText`, простое — `w:fldSimple w:instr`. Обычные поля КП и счёта (номер
страницы, оглавление, дата, слияние, формула, гиперссылка) принимаются; отказ — по образцу
на каждый обход: регистр, имя по кускам, имя из вложенного поля, колонтитул, сноска,
стандартный блок, UTF-16, ссылка на символ.
"""

from __future__ import annotations

import pytest

from hospitality.platform import office_package
from hospitality.platform.file_content import FilePurpose, RejectReason, prepare_upload
from tests.test_office_package import _OD, _R, _W, _XML, Rel, _reason, word_document


def _run(content: str) -> str:
    return f"<w:r>{content}</w:r>"


def _code(piece: str) -> str:
    return _run(f'<w:instrText xml:space="preserve">{piece}</w:instrText>')


def _complex(*runs: str, result: str = "1") -> str:
    """Сложное поле из готовых прогонов кода — кусков `_code` и вложенных полей."""
    return (
        _run('<w:fldChar w:fldCharType="begin"/>')
        + "".join(runs)
        + _run('<w:fldChar w:fldCharType="separate"/>')
        + _run(f"<w:t>{result}</w:t>")
        + _run('<w:fldChar w:fldCharType="end"/>')
    )


def _field(*code: str) -> str:
    """Сложное поле: каждый кусок кода — свой `w:instrText` в своём прогоне."""
    return _complex(*(_code(piece) for piece in code))


def _simple(instr: str) -> str:
    return f'<w:fldSimple w:instr="{instr}">{_run("<w:t>1</w:t>")}</w:fldSimple>'


def _part(root: str, paragraph: str) -> bytes:
    return (
        f'{_XML}<w:{root} xmlns:w="{_W}" xmlns:r="{_R}"><w:p>{paragraph}</w:p></w:{root}>'.encode()
    )


def _body(paragraph: str) -> bytes:
    return (
        f'{_XML}<w:document xmlns:w="{_W}" xmlns:r="{_R}"><w:body>'
        f"<w:p>{paragraph}</w:p></w:body></w:document>"
    ).encode()


def _document(paragraph: str) -> bytes:
    return word_document(parts={"word/document.xml": _body(paragraph)})


def _story(kind: str, root: str, paragraph: str) -> bytes:
    """Документ с частью `kind` (колонтитул, сноски…): поле — в ней, тело чистое."""
    rels: list[Rel] = [(f"{_R}/{kind}", f"{kind}1.xml", False)]
    types = [(f"/word/{kind}1.xml", f"{_OD}.wordprocessingml.{kind}+xml")]
    return word_document(
        rels=rels, types=types, parts={f"word/{kind}1.xml": _part(root, paragraph)}
    )


_CMD = r"C:\\Windows\\System32\\cmd.exe "


def test_ordinary_fields_are_accepted() -> None:
    paragraph = (
        _field(" PAGE ")
        + _field(r' TOC \o "1-3" \h \z \u ')
        + _field(r' DATE \@ "dd.MM.yyyy" ')
        + _field(' HYPERLINK "https://example.kz/price" ')
        + _complex(_code(" IF "), _field(" MERGEFIELD Гость "), _code(' = "1" "да" "нет" '))
        + _complex(_code(" = "), _field(" REF Сумма "), _code(" * 2 "))
        + _field(" REF LinkToPrice ")
        + _field(' COMMENTS "см. INCLUDEPICTURE и DDE" ')
        + _simple(" NUMPAGES ")
        + _run("<w:t>DDEAUTO в тексте — просто слово</w:t>")
    )
    data = _document(paragraph)
    assert prepare_upload(FilePurpose.MEMO_ATTACHMENT, data).data == data
    footer = _story("footer", "ftr", _field(" PAGE ") + _simple(" SECTIONPAGES "))
    assert prepare_upload(FilePurpose.GUEST_DOCUMENT, footer).data == footer


def _nested_name(before: str) -> str:
    """Имя поля достраивает вложенное поле: `{ DD{ QUOTE "EAUTO" } … }`."""
    return _complex(_code(before), _field(' QUOTE "EAUTO" '), _code(_CMD))


def _utf16(paragraph: str) -> bytes:
    xml = _body(paragraph).decode().replace('encoding="UTF-8"', 'encoding="UTF-16"')
    return word_document(parts={"word/document.xml": xml.encode("utf-16")})


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(_document(_field(f"DDEAUTO {_CMD}" + '"/k calc"')), id="ddeauto"),
        pytest.param(_document(_field(f" dde {_CMD}")), id="dde-lowercase"),
        pytest.param(_document(_field(" DD", "EAU", f"TO {_CMD}")), id="name-split-into-runs"),
        pytest.param(_document(_field("&#68;DEAUTO " + _CMD)), id="name-by-character-reference"),
        pytest.param(
            _document(_simple(r"INCLUDEPICTURE &quot;https://example.kz/p.png&quot; \d")),
            id="simple-includepicture",
        ),
        pytest.param(
            _document(_field(r' INCLUDEPICTURE "\\\\fileserver\\share\\logo.png" ')),
            id="unc-picture",
        ),
        pytest.param(_document(_field(' LINK Excel.Sheet.12 "C:\\\\x.xlsx" "" \\a ')), id="link"),
        pytest.param(_document(_field(r' DATABASE \d "C:\\x.mdb" \s "SELECT 1" ')), id="database"),
        pytest.param(_document(_field(' IMPORT "https://example.kz/p.png" ')), id="old-import"),
        pytest.param(_document(_nested_name(" DD")), id="name-finished-by-nested-field"),
        pytest.param(_document(_nested_name(" ")), id="name-is-nested-field"),
        pytest.param(
            _document(
                _run('<w:fldChar w:fldCharType="begin"/>')
                + _run(f"<w:delInstrText>DDEAUTO {_CMD}</w:delInstrText>")
            ),
            id="deleted-code-without-end",
        ),
        pytest.param(_story("header", "hdr", _field(' INCLUDETEXT "C:\\\\x.docx" ')), id="header"),
        pytest.param(_story("footnotes", "footnotes", _simple("DDE cmd x")), id="footnotes"),
        pytest.param(_story("comments", "comments", _field(f"DDEAUTO {_CMD}")), id="comments"),
        pytest.param(
            _story("glossaryDocument", "glossaryDocument", _simple(f"DDEAUTO {_CMD}")),
            id="glossary-document",
        ),
        pytest.param(_utf16(_field(f"DDEAUTO {_CMD}")), id="utf-16-part"),
    ],
)
def test_fields_that_pull_external_content_are_rejected(data: bytes) -> None:
    assert _reason(data) is RejectReason.EXTERNAL_CONTENT


def test_story_markup_and_size_count_like_package_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    with_dtd = _body(_field(" PAGE ")).replace(b"<w:document", b"<!DOCTYPE d []><w:document", 1)
    assert _reason(word_document(parts={"word/document.xml": with_dtd})) is (
        RejectReason.UNSUPPORTED_TYPE
    )

    big = _document(_run("<w:t>" + "текст " * 20_000 + "</w:t>"))
    assert prepare_upload(FilePurpose.MEMO_ATTACHMENT, big).data == big
    monkeypatch.setattr(office_package, "READ_MAX_BYTES", 100_000)
    assert _reason(big) is RejectReason.UNSUPPORTED_TYPE
