"""Страницы PDF картинками для печати записки (spec 0077 §5.2, §12; #1879).

Образцы PDF собираются здесь же — ими пользуются и тесты кабинета. Главное: файл отдаётся
весь или с причиной отказа, а не с пропавшей страницей или строкой.
"""

from __future__ import annotations

import io

import pytest
from fpdf import FPDF
from fpdf.enums import AccessPermission
from PIL import Image

from hospitality.platform import file_pages, file_sandbox
from hospitality.platform.file_pages import (
    MAX_PRINT_PAGES,
    PAGE_LONG_SIDE_PX,
    PagesError,
    PagesProblem,
    render_pages,
    split_pages,
)
from hospitality.platform.file_sandbox import SandboxFailedError, render_pages_isolated
from hospitality.shared.pdf_fonts import FONT_FAMILY, add_noto_sans

_RED, _BLUE = (200, 0, 0), (0, 0, 200)


def make_pdf(
    pages: int = 1, *, landscape: tuple[int, ...] = (), password: str | None = None
) -> bytes:
    """PDF со своим шрифтом; у страницы N — «Лист N» и цветное поле: у нечётной красное."""
    pdf = FPDF()
    add_noto_sans(pdf)
    if password:
        pdf.set_encryption("owner", password, permissions=AccessPermission.all())
    for number in range(1, pages + 1):
        pdf.add_page(orientation="L" if number in landscape else "P")
        pdf.set_font(FONT_FAMILY, size=24)
        pdf.cell(0, 12, f"Счёт на оплату. Лист {number}")
        pdf.set_fill_color(*(_RED if number % 2 else _BLUE))
        pdf.rect(20, 60, pdf.w - 40, pdf.h - 90, style="F")
    return bytes(pdf.output())


def raw_pdf(*objects: bytes, content: bytes = b"", page: bytes = b"") -> bytes:
    """Одностраничный PDF из готовых объектов: содержимое — 4, свои объекты — с 5."""
    stream = b"<</Length %d>>stream\n%s\nendstream" % (len(content), content)
    body = [
        b"<</Type/Catalog/Pages 2 0 R/AcroForm<</Fields[6 0 R]>>>>"
        if b"/Annots" in page
        else b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 400 200]/Contents 4 0 R" + page + b">>",
        stream,
        *objects,
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, item in enumerate(body, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj%s endobj\n" % (number, item)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    size = len(body) + 1
    return (
        out
        + b"xref\n0 %d\n0000000000 65535 f \n%strailer<</Size %d/Root 1 0 R>>\n"
        % (
            size,
            table,
            size,
        )
        + b"startxref\n%d\n%%%%EOF" % len(out)
    )


def text_without_font(text: str, *, name: bytes = b"ArialMT", mode: int = 0) -> bytes:
    """Текст шрифтом, который в файл не вложен; кириллица — именами знаков, как у старых
    программ печати в PDF."""
    names = [*range(10017, 10023), *range(10024, 10050)]  # А…Я
    names += [*range(10065, 10071), *range(10072, 10098)]  # а…я
    font = (
        b"<</Type/Font/Subtype/TrueType/BaseFont/%s/FirstChar 32/LastChar 255/Widths[%s]"
        b"/Encoding<</BaseEncoding/WinAnsiEncoding/Differences[192%s]>>>>"
    ) % (name, b"600 " * 224, b"".join(b"/afii%d" % code for code in names))
    content = b"BT /F1 24 Tf %d Tr 20 60 Td (%s) Tj ET" % (mode, text.encode("cp1251"))
    return raw_pdf(font, content=content, page=b"/Resources<</Font<</F1 5 0 R>>>>")


def _open(page: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(page))
    assert image.format == "WEBP"
    return image.convert("RGB")


def _colour(image: Image.Image) -> str:
    pixel = image.getpixel((image.width // 2, image.height // 2))
    assert isinstance(pixel, tuple)
    return "red" if pixel[0] > pixel[2] else "blue"


def _problem(data: bytes) -> tuple[PagesProblem, int | None]:
    with pytest.raises(PagesError) as caught:
        render_pages(data)
    return caught.value.problem, caught.value.pages


def test_pages_come_in_order_and_whole() -> None:
    pages = [_open(page) for page in render_pages(make_pdf(3, landscape=(2,)))]
    assert [_colour(page) for page in pages] == ["red", "blue", "red"]
    assert [max(page.size) for page in pages] == [PAGE_LONG_SIDE_PX] * 3
    assert [page.width > page.height for page in pages] == [False, True, False]
    for page in pages:
        assert page.getpixel((2, 2)) == page.getpixel((page.width - 3, page.height - 3))
        assert page.getpixel((2, 2)) == (255, 255, 255)


def test_filled_form_field_is_on_the_page() -> None:
    """Значение поля и штамп ЭЦП — пометки поверх страницы, а не её текст."""
    black_box = b"0 0 0 rg 0 0 100 50 re f"
    data = raw_pdf(
        b"<</Type/XObject/Subtype/Form/BBox[0 0 100 50]/Length %d>>stream\n%s\nendstream"
        % (len(black_box), black_box),
        b"<</Type/Annot/Subtype/Widget/FT/Tx/T(sum)/F 4/Rect[150 75 250 125]/P 3 0 R"
        b"/AP<</N 5 0 R>>>>",
        page=b"/Annots[6 0 R]",
    )
    [page] = render_pages(data)
    image = _open(page)
    assert image.getpixel((image.width // 2, image.height // 2)) == (0, 0, 0)


def test_pdf_that_cannot_be_shown_whole_is_refused_with_a_reason() -> None:
    assert _problem(make_pdf(password="1234")) == (PagesProblem.PASSWORD, None)
    assert _problem(b"%PDF-1.4\n% nothing inside\n") == (PagesProblem.BROKEN, None)
    assert _problem(make_pdf(2)[:600]) == (PagesProblem.BROKEN, None)
    too_many = MAX_PRINT_PAGES + 1
    assert _problem(make_pdf(too_many)) == (PagesProblem.TOO_MANY, too_many)
    assert len(render_pages(make_pdf(MAX_PRINT_PAGES))) == MAX_PRINT_PAGES


def test_text_that_would_vanish_is_refused() -> None:
    """Шрифта в файле нет: PDFium подставляет латинский, и кириллица пропала бы молча."""
    assert _problem(text_without_font("Счет на оплату 45")) == (PagesProblem.INCOMPLETE, None)
    assert len(render_pages(text_without_font("Invoice 45"))) == 1
    # Невидимый слой распознанного скана на бумагу не идёт — файлу он не мешает.
    assert len(render_pages(text_without_font("Счет на оплату 45", mode=3))) == 1


def test_pages_over_the_ceiling_are_too_heavy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_pages, "PAGES_MAX_BYTES", 1000)
    assert _problem(make_pdf()) == (PagesProblem.TOO_HEAVY, None)


def test_huge_picture_inside_is_too_heavy(monkeypatch: pytest.MonkeyPatch) -> None:
    out = io.BytesIO()
    Image.new("RGB", (300, 200), _RED).save(out, format="PDF")
    assert len(render_pages(out.getvalue())) == 1
    monkeypatch.setattr(file_pages, "_IMAGE_MAX_PIXELS", 300 * 200 - 1)
    assert _problem(out.getvalue()) == (PagesProblem.TOO_HEAVY, None)


async def test_sandbox_returns_pages_and_reasons() -> None:
    """Настоящий дочерний процесс: страницы, пароль и число страниц сверх предела."""
    pages = await render_pages_isolated(make_pdf(2, landscape=(2,)))
    assert [_colour(_open(page)) for page in pages] == ["red", "blue"]
    with pytest.raises(PagesError) as caught:
        await render_pages_isolated(make_pdf(password="1234"))
    assert caught.value.problem is PagesProblem.PASSWORD
    with pytest.raises(PagesError) as caught:
        await render_pages_isolated(make_pdf(MAX_PRINT_PAGES + 2))
    assert (caught.value.problem, caught.value.pages) == (
        PagesProblem.TOO_MANY,
        MAX_PRINT_PAGES + 2,
    )


async def test_child_killed_on_this_file_is_a_verdict_about_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ребёнок умер на файле, а на пустом входе жив — «слишком тяжёлый»; мёртв и там — сбой."""
    alive = True

    async def dying(operation: str, data: bytes) -> tuple[dict[str, object], bytes] | None:
        if data or not alive:
            raise SandboxFailedError("exit -24")
        return {}, b""

    monkeypatch.setattr(file_sandbox, "_run_child", dying)
    with pytest.raises(PagesError) as caught:
        await render_pages_isolated(b"%PDF-1.4")
    assert caught.value.problem is PagesProblem.TOO_HEAVY
    alive = False
    with pytest.raises(SandboxFailedError):
        await render_pages_isolated(b"%PDF-1.4")


async def test_timeout_is_too_heavy(monkeypatch: pytest.MonkeyPatch) -> None:
    async def silent(operation: str, data: bytes) -> None:
        return None

    monkeypatch.setattr(file_sandbox, "_run_child", silent)
    with pytest.raises(PagesError) as caught:
        await render_pages_isolated(b"%PDF-1.4")
    assert caught.value.problem is PagesProblem.TOO_HEAVY


def test_answer_of_the_child_is_checked() -> None:
    page = b"RIFF\x00\x00\x00\x00WEBPdata"
    size = len(page)
    assert split_pages([size, size], page * 2) == (page, page)
    for sizes, body in (
        (None, page),
        ([], b""),
        ([size] * (MAX_PRINT_PAGES + 1), page * (MAX_PRINT_PAGES + 1)),
        ([size], page + b"extra"),
        ([size, size], page),
        ([-1], page),
        (["1"], page),
        ([4], b"<svg"),
    ):
        with pytest.raises(ValueError, match="page"):
            split_pages(sizes, body)
