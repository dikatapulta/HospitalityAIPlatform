"""Упрощённый вид файла Word и Excel (spec 0077 §5.2, #1911): что в нём есть и чего не показать.

Точной вёрстки здесь нет: Word — абзацы, списки и таблицы (`office_word.py`), Excel — листы
со значениями, как их пишет Excel, и картинками под таблицей (`office_excel.py`). Всё, что
не показано или показано иначе, названо в `gaps`: подписывающий не должен думать, что видит
весь файл, если видит не весь.

`read_office` исполняется только в дочернем процессе песочницы (`file_sandbox.
read_office_isolated`, FOUNDATION §11): файл принёс человек. `read_answer` зовёт родитель:
ответ ребёнка на веру не берётся. Модуль подключается лениво — остальным операциям песочницы
pydantic не нужен.
"""

from __future__ import annotations

import enum
import io
import zipfile
import zlib
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal
from xml.parsers import expat

from pydantic import BaseModel, ConfigDict, Field

from hospitality.platform.office_package import ForbiddenMarkupError, OfficePackageError
from hospitality.platform.office_parts import BrokenPartError, OfficeParts, TooBigError

# Просмотр открывают и на телефоне: столько абзацев, кусков текста и ячеек он ещё прокручивает.
MAX_NODES: Final = 60_000
MAX_CHARS: Final = 1_000_000
MAX_IMAGES: Final = 100
IMAGES_MAX_BYTES: Final = 24 * 1024 * 1024  # как у страниц PDF (`file_pages.py`)
# Знак текста в JSON — до 6 байт, узел — до двухсот байт полей.
ANSWER_MAX_BYTES: Final = IMAGES_MAX_BYTES + 6 * MAX_CHARS + 200 * MAX_NODES
# Старый DOC и XLS и любой файл Office под паролем — один и тот же контейнер OLE.
_OLE: Final = b"\xd0\xcf\x11\xe0"
_ENCRYPTED: Final = "EncryptedPackage".encode("utf-16-le")


class OfficeProblem(enum.StrEnum):
    """Почему файла не показать."""

    PASSWORD = "password"  # noqa: S105 — причина отказа, а не пароль
    BROKEN = "broken"
    OLD_FORMAT = "old_format"
    TOO_BIG = "too_big"


class OfficeError(Exception):
    def __init__(self, problem: OfficeProblem) -> None:
        super().__init__(problem.value)
        self.problem = problem


class GapKind(enum.StrEnum):
    """Чего упрощённый вид не показывает или показывает не так, как сам файл."""

    CHART = "chart"
    DIAGRAM = "diagram"
    PICTURE = "picture"
    SHAPE = "shape"
    TEXT_BOX = "text_box"
    OBJECT = "object"
    FORM = "form"
    COMMENT = "comment"
    HIDDEN_TEXT = "hidden_text"
    CHANGES = "changes"
    EQUATION = "equation"
    SYMBOL = "symbol"
    HIDDEN_SHEET = "hidden_sheet"
    HEADER_FOOTER = "header_footer"
    SHEET_PICTURES = "sheet_pictures"  # картинки листа показаны под таблицей, а не на местах
    CHART_SHEET = "chart_sheet"
    HIDDEN_ROWS = "hidden_rows"
    HIDDEN_COLUMNS = "hidden_columns"
    HIDDEN_VALUE = "hidden_value"
    NO_RESULT = "no_result"
    NUMBER_FORMAT = "number_format"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OfficeGap(_Model):
    kind: GapKind
    count: int = 1
    sheet: str = ""  # лист книги, к которому это относится
    detail: str = ""  # «5–8, 12», «B5, C7» или имена листов


class TextRun(_Model):
    """Кусок строки одного вида или картинка (`image` — номер среди картинок файла)."""

    text: str = ""
    image: int | None = Field(default=None, ge=0)
    width: int = Field(default=0, ge=0)  # ширина картинки в документе, точек экрана; 0 — неизвестна
    bold: bool = False
    italic: bool = False
    strike: bool = False
    sup: bool = False
    sub: bool = False
    change: Literal["", "ins", "del"] = ""
    note: bool = False  # слова просмотра вместо того, что не показать, а не текст файла


class Paragraph(_Model):
    type: Literal["p"]
    runs: list[TextRun]
    level: int = Field(default=0, ge=0, le=6)  # заголовок; 0 — обычный текст
    marker: str = ""  # номер или знак пункта списка
    indent: int = Field(default=0, ge=0, le=8)
    align: Literal["", "center", "right"] = ""


class TableCell(_Model):
    blocks: list[Block]
    cols: int = Field(default=1, ge=1, le=MAX_NODES)
    rows: int = Field(default=1, ge=1, le=MAX_NODES)


class Table(_Model):
    type: Literal["table"]
    rows: list[list[TableCell]]


class Frame(_Model):
    """Часть документа не из основного текста: колонтитул, надпись, сноски."""

    type: Literal["frame"]
    title: str
    blocks: list[Block]


type Block = Annotated[Paragraph | Table | Frame, Field(discriminator="type")]


class GridCell(_Model):
    text: str
    runs: list[TextRun] = []  # куски разного вида внутри ячейки; пусто — вид у всей ячейки один
    number: bool = False
    bold: bool = False
    strike: bool = False
    note: bool = False
    cols: int = Field(default=1, ge=1, le=MAX_NODES)
    rows: int = Field(default=1, ge=1, le=MAX_NODES)


class GridRow(_Model):
    number: int  # номер строки в Excel
    cells: list[str | GridCell]  # закрытые объединением не повторяются


class SheetPicture(_Model):
    image: int = Field(ge=0)  # номер среди картинок файла
    place: str  # ячейка левого верхнего угла картинки, «B5»
    width: int = Field(default=0, ge=0)  # точек экрана; 0 — неизвестна


class Sheet(_Model):
    name: str
    columns: list[str]  # буквы столбцов Excel; пропуск букв — пустые или скрытые столбцы
    rows: list[GridRow]
    pictures: list[SheetPicture] = []  # под таблицей, по порядку мест на листе


class OfficeDocument(_Model):
    kind: Literal["word", "excel"]
    blocks: list[Block] = []
    sheets: list[Sheet] = []
    gaps: list[OfficeGap] = []


@dataclass(frozen=True, slots=True)
class OfficeFile:
    document: OfficeDocument
    images: tuple[bytes, ...]  # WebP


class Budget:
    """Сколько ещё поместится в просмотр; кончилось — `TooBigError`.

    Считается всё, что уходит в ответ, а не только текст: и номер пункта, и имя листа, и пустая
    таблица.
    """

    def __init__(self) -> None:
        self._nodes = MAX_NODES
        self._chars = MAX_CHARS

    def take(self, nodes: int, chars: int = 0) -> None:
        self._nodes -= nodes
        self._chars -= chars
        if self._nodes < 0 or self._chars < 0:
            raise TooBigError("too much to show")


class Gaps:
    """Счёт того, что не показано, — по виду и листу, в порядке появления."""

    def __init__(self, budget: Budget) -> None:
        self._budget = budget
        self._found: dict[tuple[GapKind, str], OfficeGap] = {}

    def add(self, kind: GapKind, *, count: int = 1, sheet: str = "", detail: str = "") -> None:
        if gap := self._found.get((kind, sheet)):
            gap.count += count
            return
        self._budget.take(1, len(sheet) + len(detail))
        self._found[kind, sheet] = OfficeGap(kind=kind, count=count, sheet=sheet, detail=detail)

    def list(self) -> list[OfficeGap]:
        return list(self._found.values())


def read_office(data: bytes) -> OfficeFile:
    """Содержимое DOCX или XLSX; не показать — `OfficeError` с причиной."""
    from hospitality.platform.office_excel import read_book
    from hospitality.platform.office_word import read_document

    if data.startswith(_OLE):
        locked = _ENCRYPTED in data
        raise OfficeError(OfficeProblem.PASSWORD if locked else OfficeProblem.OLD_FORMAT)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            parts = OfficeParts(archive)
            main = parts.main()
            root = parts.tree(main)
            if root.tag == "w:document":
                return read_document(parts, main, root)
            if root.tag == "x:workbook":
                return read_book(parts, main, root)
            raise BrokenPartError("neither a document nor a workbook")
    except TooBigError as exc:
        raise OfficeError(OfficeProblem.TOO_BIG) from exc
    except (
        BrokenPartError,
        OfficePackageError,
        ForbiddenMarkupError,
        expat.ExpatError,
        zipfile.BadZipFile,
        zlib.error,
        KeyError,
        ValueError,
        EOFError,
        NotImplementedError,
        OSError,
        RuntimeError,  # zip под паролем
    ) as exc:
        raise OfficeError(OfficeProblem.BROKEN) from exc


def write_answer(shown: OfficeFile) -> tuple[dict[str, Any], bytes]:
    """Ответ ребёнка: заголовок и тело для `read_answer`; больше потолка — `OfficeError`."""
    document = shown.document.model_dump_json(exclude_defaults=True).encode()
    if len(document) + sum(map(len, shown.images)) > ANSWER_MAX_BYTES:
        raise OfficeError(OfficeProblem.TOO_BIG)
    header = {"document": len(document), "images": [len(image) for image in shown.images]}
    return header, b"".join((document, *shown.images))


def read_answer(size: object, image_sizes: object, body: bytes) -> OfficeFile:
    """Ответ ребёнка (JSON документа и склеенные WebP) → файл; не то — `ValueError`."""
    if not isinstance(size, int) or not isinstance(image_sizes, list):
        raise ValueError("malformed office answer")
    if len(body) > ANSWER_MAX_BYTES or len(image_sizes) > MAX_IMAGES:
        raise ValueError("office answer over the ceiling")
    document = OfficeDocument.model_validate_json(body[:size])
    images: list[bytes] = []
    offset = size
    for length in image_sizes:
        if not isinstance(length, int) or length <= 0:
            raise ValueError("bad image size")
        image = body[offset : offset + length]
        offset += length
        if len(image) != length or not (image.startswith(b"RIFF") and image[8:12] == b"WEBP"):
            raise ValueError("image is not WebP")
        images.append(image)
    if offset != len(body):
        raise ValueError("extra bytes after images")
    return OfficeFile(document, tuple(images))
