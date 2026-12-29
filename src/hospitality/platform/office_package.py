"""Пакет Word или Excel (DOCX, XLSX): что в нём есть, кроме текста и таблиц (spec 0047 §4, sec#62).

Документ откроют на компьютере отеля, поэтому принимается он без исполняемого и без того,
что программа подтянет сама: макросы (`vbaProject` под любым именем — по типу содержимого
и по типу связи, а не по имени части), элементы ActiveX, встроенные объекты OLE, связи
с внешними книгами и данными, подключённый шаблон, встроенный фрагмент `altChunk` (Word
импортирует его содержимое — RTF, HTML, MHT — при открытии, sec#63), любая связь с адресом
вне пакета и поле Word, которое тянет внешнее (`DDE`, `DDEAUTO`, `INCLUDEPICTURE`,
`INCLUDETEXT`, `LINK`, `DATABASE` и старые имена `INCLUDE`, `IMPORT`; sec#63) — в теле,
колонтитулах, сносках, примечаниях и стандартных блоках.
Исключение — обычная гиперссылка `http`, `https` или `mailto`: она есть почти в каждом КП
и счёте. Встроенная книга диаграммы (`word/embeddings/*.xlsx`) проверяется тем же разбором
на один уровень вглубь, глубже — отказ (решение окна — founder-review PR #1749).

`[Content_Types].xml` и все `*.rels` разбираются XML-парсером без DTD и сущностей, с потолком
размера части, числа частей и суммы прочитанного: тип сравнивается по значению атрибута после
разбора, а не подстрокой байтов. Имена частей в OPC без учёта регистра: два имени,
отличающиеся только регистром, — отказ. Модуль ничего не знает о назначениях файла и кодах
ошибок: вердикт переводит `file_content.prepare_upload`.

Поля ищутся в частях, на которые указывает связь текста документа (главная часть,
колонтитул, сноски, примечания, стандартные блоки), — тем же expat, потоком, в сумме
прочитанного. Код сложного поля Word собирает из всех `w:instrText` между `begin`
и `separate`, поэтому имя, разрезанное на куски (`DD` + `EAUTO`), собирается так же; имя,
которое достраивает вложенное поле, — отказ: что оно вычислит, разбор не знает.
"""

from __future__ import annotations

import enum
import io
import posixpath
import string
import zipfile
import zlib
from typing import Final, NoReturn
from urllib.parse import unquote, urlsplit
from xml.parsers import expat

# Обычный документ — десятки частей, большая книга — сотни; тысячи — уже не документ.
MAX_PARTS: Final = 5000
# `[Content_Types].xml` и одна `*.rels` — килобайты у любого настоящего файла.
XML_PART_MAX_BYTES: Final = 1024 * 1024
# Сумма прочитанного из архива (XML и встроенные книги вместе): разбор не распакует больше.
READ_MAX_BYTES: Final = 32 * 1024 * 1024

_CONTENT_TYPES: Final = "[content_types].xml"
# Метки в типе содержимого и в типе связи (значение — в нижнем регистре).
_MACRO_MARKERS: Final = ("macroenabled", "vbaproject", "vbadata", "macrosheet")
_EXTERNAL_MARKERS: Final = (
    "activex",
    "oleobject",
    "externallink",
    "attachedtemplate",
    "afchunk",
    "spreadsheetml.connections",
    "querytable",
)
_LINK_SCHEMES: Final = frozenset({"http", "https", "mailto"})
# Связи на части с текстом документа — в них Word вычисляет поля (окончание типа связи).
_STORY_RELATIONSHIPS: Final = (
    "/officedocument",
    "/header",
    "/footer",
    "/footnotes",
    "/endnotes",
    "/comments",
    "/glossarydocument",
)
# Поля Word, которые при открытии или обновлении тянут внешнее: команду или данные по DDE,
# картинку и текст из файла или по адресу, объект и базу данных вне пакета.
_EXTERNAL_FIELDS: Final = frozenset(
    {"dde", "ddeauto", "includepicture", "includetext", "include", "import", "link", "database"}
)
_FIELD_CODE_ELEMENTS: Final = frozenset({"instrText", "delInstrText"})
_STREAM_CHUNK: Final = 64 * 1024


class OfficeVerdict(enum.StrEnum):
    MACROS = "macros"  # исполняемый код
    EXTERNAL = "external"  # встроенный объект или связь вне пакета
    BROKEN = "broken"  # не пакет, битый архив, разметка или потолок


class OfficePackageError(Exception):
    """Пакет не принят; `verdict` переводит `file_content` в причину отказа."""

    def __init__(self, verdict: OfficeVerdict, detail: str) -> None:
        super().__init__(detail)
        self.verdict = verdict


class ForbiddenMarkupError(Exception):
    """DTD или объявление сущности в части пакета."""


class _Budget:
    def __init__(self) -> None:
        self.left = READ_MAX_BYTES

    def take(self, size: int) -> None:
        if size > self.left:
            raise OfficePackageError(OfficeVerdict.BROKEN, "package reads over the ceiling")
        self.left -= size


def inspect_package(data: bytes) -> None:
    """Пакет без макросов, встроенных объектов и внешних связей; иначе — `OfficePackageError`."""
    _inspect(data, depth=0, budget=_Budget())


def _inspect(data: bytes, *, depth: int, budget: _Budget) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            parts = package_parts(archive)
            types = parts.get(_CONTENT_TYPES)
            if types is None:
                raise OfficePackageError(OfficeVerdict.BROKEN, "no [Content_Types].xml")
            for attrs in _elements(_read_xml(archive, types, budget), {"Default", "Override"}):
                _check_type(attrs.get("ContentType", ""))
            embedded = {name for name in parts if "embeddings" in name.split("/")[:-1]}
            stories: set[str] = set()
            for name, info in parts.items():
                if name.endswith(".rels"):
                    packages, texts = _relationships(name, _read_xml(archive, info, budget))
                    embedded |= packages
                    stories |= texts
            for name in sorted(stories & parts.keys()):
                _check_fields(archive, parts[name], budget)
            for name in sorted(embedded):
                if depth > 0:
                    raise OfficePackageError(OfficeVerdict.EXTERNAL, "nested embedded object")
                part = parts.get(name)
                if part is None:
                    raise OfficePackageError(OfficeVerdict.BROKEN, "embedded part is missing")
                budget.take(part.file_size)
                _inspect_embedded(archive.read(part), budget)
    except OfficePackageError:
        raise
    except (
        zipfile.BadZipFile,
        zlib.error,
        KeyError,
        ValueError,
        EOFError,
        NotImplementedError,
        OSError,
        RuntimeError,  # zip под паролем
    ) as exc:
        raise OfficePackageError(OfficeVerdict.BROKEN, "broken office file") from exc


def package_parts(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """Части пакета по имени в нижнем регистре; каталоги пропускаются."""
    infos = archive.infolist()
    if len(infos) > MAX_PARTS:
        raise OfficePackageError(OfficeVerdict.BROKEN, f"{len(infos)} parts")
    parts: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        name = info.filename.lower().lstrip("/")
        if info.filename.endswith("/"):
            continue
        if name in parts:
            raise OfficePackageError(OfficeVerdict.BROKEN, "duplicate part name")
        if name.endswith("vbaproject.bin"):
            raise OfficePackageError(OfficeVerdict.MACROS, "vbaProject.bin inside")
        parts[name] = info
    return parts


def _read_xml(archive: zipfile.ZipFile, info: zipfile.ZipInfo, budget: _Budget) -> bytes:
    # Больше `file_size` zipfile не распакует, а разошедшийся CRC — BadZipFile.
    if info.file_size > XML_PART_MAX_BYTES:
        raise OfficePackageError(OfficeVerdict.BROKEN, "oversized package part")
    budget.take(info.file_size)
    return archive.read(info)


def _forbid(*_: object) -> NoReturn:
    raise ForbiddenMarkupError


def xml_parser() -> expat.XMLParserType:
    """Разбор с именами «пространство локальное»; DTD и сущности — `ForbiddenMarkupError`."""
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.UnparsedEntityDeclHandler = _forbid
    parser.ExternalEntityRefHandler = _forbid
    return parser


def _elements(data: bytes, wanted: set[str]) -> list[dict[str, str]]:
    """Атрибуты элементов `wanted` по локальному имени; DTD и сущности — отказ."""
    found: list[dict[str, str]] = []

    def start(name: str, attrs: dict[str, str]) -> None:
        if name.rpartition(" ")[2] in wanted:
            found.append(attrs)

    parser = xml_parser()
    parser.StartElementHandler = start
    try:
        parser.Parse(data, True)
    except (ForbiddenMarkupError, expat.ExpatError) as exc:
        raise OfficePackageError(OfficeVerdict.BROKEN, "package part markup") from exc
    return found


def _check_type(value: str) -> None:
    """Тип содержимого или тип связи — по значению после разбора XML."""
    lowered = value.strip().lower()
    if any(marker in lowered for marker in _MACRO_MARKERS):
        raise OfficePackageError(OfficeVerdict.MACROS, "macro part type")
    if any(marker in lowered for marker in _EXTERNAL_MARKERS):
        raise OfficePackageError(OfficeVerdict.EXTERNAL, "embedded or linked part type")


def _relationships(rels_name: str, data: bytes) -> tuple[set[str], set[str]]:
    """Проверить связи одной `*.rels`; вернуть части встроенных пакетов (тип `package`)
    и части с текстом документа (`_STORY_RELATIONSHIPS`)."""
    # word/_rels/document.xml.rels — связи части word/document.xml: цели — от каталога word/.
    source_dir = posixpath.dirname(posixpath.dirname(rels_name))
    packages: set[str] = set()
    stories: set[str] = set()
    for attrs in _elements(data, {"Relationship"}):
        rel_type = attrs.get("Type", "").strip().lower()
        target = attrs.get("Target", "")
        _check_type(rel_type)
        if _points_outside(attrs.get("TargetMode", ""), target):
            if not (rel_type.endswith("/hyperlink") and _plain_link(target)):
                raise OfficePackageError(OfficeVerdict.EXTERNAL, "external relationship")
        elif rel_type.endswith("/package"):
            packages.add(resolve_target(source_dir, target))
        elif rel_type.endswith(_STORY_RELATIONSHIPS):
            stories.add(resolve_target(source_dir, target))
    return packages, stories


def _points_outside(mode: str, target: str) -> bool:
    stripped = target.strip()
    return (
        mode.strip().lower() == "external"
        or bool(urlsplit(stripped).scheme)
        or stripped.startswith(("\\\\", "//"))
    )


def _plain_link(target: str) -> bool:
    # urlsplit сам отбрасывает ведущие пробелы и управляющие символы, табуляцию и переводы строк.
    return urlsplit(target).scheme.lower() in _LINK_SCHEMES


def resolve_target(source_dir: str, target: str) -> str:
    path = unquote(target.strip()).lower()
    joined = path if path.startswith("/") else posixpath.join(source_dir, path)
    return posixpath.normpath(joined).lstrip("/")


def _inspect_embedded(data: bytes, budget: _Budget) -> None:
    """Встроенный пакет — тот же разбор уровнем глубже; не пакет — встроенный объект."""
    if not data.startswith(b"PK\x03\x04"):
        raise OfficePackageError(OfficeVerdict.EXTERNAL, "embedded object")
    try:
        _inspect(data, depth=1, budget=budget)
    except OfficePackageError as exc:
        if exc.verdict is OfficeVerdict.BROKEN:
            raise OfficePackageError(OfficeVerdict.EXTERNAL, f"embedded object: {exc}") from exc
        raise


def _check_fields(archive: zipfile.ZipFile, info: zipfile.ZipInfo, budget: _Budget) -> None:
    """Поля Word одной части с текстом документа — потоком, в сумме прочитанного."""
    fields = _FieldCodes()
    parser = xml_parser()
    parser.buffer_text = True
    parser.StartElementHandler = fields.start
    parser.EndElementHandler = fields.end
    parser.CharacterDataHandler = fields.text
    try:
        with archive.open(info) as stream:
            while chunk := stream.read(_STREAM_CHUNK):
                budget.take(len(chunk))
                parser.Parse(chunk, False)
        parser.Parse(b"", True)
    except (ForbiddenMarkupError, expat.ExpatError) as exc:
        raise OfficePackageError(OfficeVerdict.BROKEN, "story part markup") from exc
    fields.finish()


class _FieldCodes:
    """Коды полей одной части по ходу разбора; внешнее поле — `OfficePackageError`."""

    def __init__(self) -> None:
        # Открытые сложные поля изнутри наружу: куски кода (`None` — здесь вложенное поле);
        # `None` вместо кода — поле уже после `separate`, код проверен.
        self.open: list[list[str | None] | None] = []
        self.in_code = 0  # глубина внутри w:instrText

    def start(self, name: str, attrs: dict[str, str]) -> None:
        local = name.rpartition(" ")[2]
        if self.in_code:
            self.in_code += 1
        elif local in _FIELD_CODE_ELEMENTS:
            self.in_code = 1
        elif local == "fldSimple":
            self._nested()
            _check_field([_attribute(attrs, "instr")])
        elif local == "fldChar":
            self._boundary(_attribute(attrs, "fldCharType").strip().lower())

    def end(self, _name: str) -> None:
        if self.in_code:
            self.in_code -= 1

    def text(self, data: str) -> None:
        if self.in_code and self.open and (code := self.open[-1]) is not None:
            code.append(data)

    def _nested(self) -> None:
        """Поле внутри кода открытого поля: его результат станет частью того кода."""
        if self.open and (outer := self.open[-1]) is not None:
            outer.append(None)

    def _boundary(self, kind: str) -> None:
        if kind == "begin":
            self._nested()
            self.open.append([])
        elif kind == "separate" and self.open and (code := self.open[-1]) is not None:
            _check_field(code)
            self.open[-1] = None
        elif kind == "end" and self.open and (code := self.open.pop()) is not None:
            _check_field(code)

    def finish(self) -> None:
        """Поля без `end` к концу части — тоже по коду."""
        for code in self.open:
            if code is not None:
                _check_field(code)


def _attribute(attrs: dict[str, str], local: str) -> str:
    return next((value for key, value in attrs.items() if key.rpartition(" ")[2] == local), "")


def _check_field(code: list[str | None]) -> None:
    """Имя поля — первые латинские буквы кода; внешнее имя или имя, которое достраивает
    вложенное поле, — отказ."""
    text = ""
    for piece in code:
        if piece is None:
            lead = text.lstrip()
            if len(_leading_name(lead)) == len(lead):
                raise OfficePackageError(OfficeVerdict.EXTERNAL, "field name from nested field")
            break
        text += piece
    if _leading_name(text.lstrip()).lower() in _EXTERNAL_FIELDS:
        raise OfficePackageError(OfficeVerdict.EXTERNAL, "external field")


def _leading_name(text: str) -> str:
    return text[: len(text) - len(text.lstrip(string.ascii_letters))]
