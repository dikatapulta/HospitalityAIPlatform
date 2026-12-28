"""Страницы PDF картинками — печать записки вместе с приложениями (spec 0077 §5.2, #1879).

Чистые функции без БД и хранилища. `render_pages` исполняется только в дочернем процессе
песочницы (`file_sandbox.render_pages_isolated`, FOUNDATION §11): PDF принёс человек, и PDFium —
родной код — грузится лишь там. `split_pages` зовёт родитель: ответ ребёнка на веру не берётся.

Файл отдаётся весь или никак: пропавшую страницу или строку на бумаге не заметить. Поэтому
отказ (`PagesError`) — не только пароль, порча и предел, но и текст без своих шрифтов: PDFium
молча не рисует кириллицу, если шрифт в файл не вложен.
"""

from __future__ import annotations

import enum
import io
from collections.abc import Iterator
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from pypdfium2 import PdfDocument, PdfPage, PdfTextObj

MAX_PRINT_PAGES: Final = 30
# Длинная сторона страницы: A4 — около 170 точек на дюйм, мелкий текст счёта читается.
PAGE_LONG_SIDE_PX: Final = 2000
# Скан страницы — 0,2–0,4 МБ, страница каталога с фотографиями — до 0,8 МБ.
PAGES_MAX_BYTES: Final = 24 * 1024 * 1024
PAGE_CONTENT_TYPE: Final = "image/webp"
# Картинка внутри PDF крупнее не поместится в память ребёнка, и PDFium молча её пропустит.
_IMAGE_MAX_PIXELS: Final = 100_000_000
_WEBP_QUALITY: Final = 80
_WEBP_METHOD: Final = 2  # вдвое быстрее умолчания, размер почти тот же
# Рисунки этих шрифтов есть в самом PDFium.
_BUILT_IN_SYMBOLS: Final = frozenset({"Symbol", "ZapfDingbats"})


class PagesProblem(enum.StrEnum):
    """Почему страниц нет — причина стоит на листе вместо них."""

    PASSWORD = "password"  # noqa: S105 — причина отказа, а не пароль
    BROKEN = "broken"
    TOO_MANY = "too_many"
    TOO_HEAVY = "too_heavy"
    # Напечатался бы с пропусками: шрифт не вложен или форма XFA, которую рисует только Acrobat.
    INCOMPLETE = "incomplete"


class PagesError(Exception):
    """Страницы PDF не показать целиком; `pages` — сколько их, у `TOO_MANY`."""

    def __init__(self, problem: PagesProblem, pages: int | None = None) -> None:
        super().__init__(problem.value)
        self.problem = problem
        self.pages = pages


def render_pages(data: bytes) -> list[bytes]:
    """Все страницы PDF по порядку — WebP на белом, с полями форм и пометками."""
    import pypdfium2 as pdfium
    from pypdfium2 import raw

    try:
        document = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        locked = exc.err_code == raw.FPDF_ERR_PASSWORD
        raise PagesError(PagesProblem.PASSWORD if locked else PagesProblem.BROKEN) from exc
    try:
        if document.get_formtype() == raw.FORMTYPE_XFA_FULL:
            raise PagesError(PagesProblem.INCOMPLETE)
        document.init_forms()  # до страниц: иначе заполненные поля и штамп ЭЦП не рисуются
        return _render_all(document)
    except pdfium.PdfiumError as exc:
        raise PagesError(PagesProblem.BROKEN) from exc


def _render_all(document: PdfDocument) -> list[bytes]:
    count = len(document)
    if count > MAX_PRINT_PAGES:
        raise PagesError(PagesProblem.TOO_MANY, count)
    if count == 0:
        raise PagesError(PagesProblem.BROKEN)
    rendered: list[bytes] = []
    total = 0
    for index in range(count):
        page = document[index]
        _require_whole(page)
        rendered.append(_page_image(page))
        page.close()
        total += len(rendered[-1])
        if total > PAGES_MAX_BYTES:
            raise PagesError(PagesProblem.TOO_HEAVY)
    return rendered


def _page_image(page: PdfPage) -> bytes:
    long_side = max(page.get_size())
    if long_side <= 0:
        raise PagesError(PagesProblem.BROKEN)
    image = page.render(scale=PAGE_LONG_SIDE_PX / long_side).to_pil().convert("RGB")
    out = io.BytesIO()
    image.save(out, format="WEBP", quality=_WEBP_QUALITY, method=_WEBP_METHOD)
    return out.getvalue()


def _require_whole(page: PdfPage) -> None:
    """Страница нарисуется целиком — иначе `PagesError`."""
    from pypdfium2 import raw

    textpage = None
    for item in page.get_objects():
        if item.type == raw.FPDF_PAGEOBJ_IMAGE:
            width, height = item.get_px_size()
            if width * height > _IMAGE_MAX_PIXELS:
                raise PagesError(PagesProblem.TOO_HEAVY)
        elif item.type == raw.FPDF_PAGEOBJ_TEXT and _may_vanish(item):
            textpage = textpage or page.get_textpage()
            item.textpage = textpage
            if not _is_latin(item):
                raise PagesError(PagesProblem.INCOMPLETE)


def _may_vanish(text: PdfTextObj) -> bool:
    """Видимый текст шрифтом, которого в файле нет: вместо него PDFium возьмёт свой, латинский."""
    from pypdfium2 import raw

    font = text.get_font()
    if font.is_embedded or font.get_base_name() in _BUILT_IN_SYMBOLS:
        return False
    # Невидимый — распознанный слой скана: на бумагу он не идёт.
    mode: int = raw.FPDFTextObj_GetTextRenderMode(text)
    return mode != int(raw.FPDF_TEXTRENDERMODE_INVISIBLE)


def _is_latin(text: PdfTextObj) -> bool:
    import pypdfium2 as pdfium

    try:
        content = "".join(text.extract().split())
        content.encode("cp1252")
    except UnicodeEncodeError:
        return False
    except pdfium.PdfiumError:  # знаков у объекта нет
        return True
    return True


def split_pages(sizes: object, body: bytes) -> tuple[bytes, ...]:
    """Ответ ребёнка (длины и склеенные WebP) → страницы; не то — `ValueError`."""
    if not isinstance(sizes, list) or not 0 < len(sizes) <= MAX_PRINT_PAGES:
        raise ValueError("wrong number of pages")
    if len(body) > PAGES_MAX_BYTES:
        raise ValueError("pages over the ceiling")
    return tuple(_split(sizes, body))


def _split(sizes: list[object], body: bytes) -> Iterator[bytes]:
    offset = 0
    for size in sizes:
        if not isinstance(size, int) or size <= 0:
            raise ValueError("bad page size")
        page = body[offset : offset + size]
        offset += size
        if len(page) != size or not (page.startswith(b"RIFF") and page[8:12] == b"WEBP"):
            raise ValueError("page is not WebP")
        yield page
    if offset != len(body):
        raise ValueError("extra bytes after pages")
