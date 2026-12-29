"""Чтение пакета Word и Excel для просмотра: части, связи, XML (spec 0077 §5.2, #1911).

Файл принёс человек, поэтому модуль исполняется только в дочернем процессе песочницы
(`file_sandbox.read_office_isolated`, FOUNDATION §11). Приём уже отверг макросы, встроенные
объекты и связи наружу (`office_package.py`); здесь — пределы самого разбора: сумма
распакованного, число и вложенность элементов XML, DTD и сущности — отказ.

Имена элементов и атрибутов приводятся к коротким (`w:p`, `r:id`): одни и те же части Word
и Excel пишут в двух наборах пространств имён — обычном и «Strict Open XML».
"""

from __future__ import annotations

import posixpath
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final
from xml.etree.ElementTree import Element, TreeBuilder

from hospitality.platform.office_package import package_parts, resolve_target, xml_parser

# Файл до 10 МБ; честный документ распаковывается в единицы, книга — в десятки мегабайт.
READ_MAX_BYTES: Final = 64 * 1024 * 1024
MAX_ELEMENTS: Final = 600_000
# У настоящего документа глубина — десятки: таблица в надписи внутри таблицы — около 35.
MAX_DEPTH: Final = 128
_CHUNK: Final = 64 * 1024

_OOXML: Final = "http://schemas.openxmlformats.org/"
_STRICT: Final = "http://purl.oclc.org/ooxml/"
_MS: Final = "http://schemas.microsoft.com/office/"
_PREFIXES: Final = {
    f"{_OOXML}wordprocessingml/2006/main": "w",
    f"{_STRICT}wordprocessingml/main": "w",
    f"{_OOXML}spreadsheetml/2006/main": "x",
    f"{_STRICT}spreadsheetml/main": "x",
    f"{_OOXML}officeDocument/2006/relationships": "r",
    f"{_STRICT}officeDocument/relationships": "r",
    f"{_OOXML}package/2006/relationships": "rel",
    f"{_OOXML}drawingml/2006/main": "a",
    f"{_STRICT}drawingml/main": "a",
    f"{_OOXML}drawingml/2006/picture": "pic",
    f"{_STRICT}drawingml/picture": "pic",
    f"{_OOXML}drawingml/2006/wordprocessingDrawing": "wp",
    f"{_STRICT}drawingml/wordprocessingDrawing": "wp",
    f"{_OOXML}drawingml/2006/spreadsheetDrawing": "xdr",
    f"{_STRICT}drawingml/spreadsheetDrawing": "xdr",
    f"{_OOXML}drawingml/2006/chart": "c",
    f"{_STRICT}drawingml/chart": "c",
    f"{_OOXML}drawingml/2006/diagram": "dgm",
    f"{_STRICT}drawingml/diagram": "dgm",
    f"{_OOXML}officeDocument/2006/math": "m",
    f"{_STRICT}officeDocument/math": "m",
    f"{_OOXML}markup-compatibility/2006": "mc",
    f"{_MS}word/2010/wordprocessingShape": "wps",
    f"{_MS}drawing/2014/chartex": "cx",
    f"{_MS}spreadsheetml/2009/9/main": "x14",
    "urn:schemas-microsoft-com:vml": "v",
    "urn:schemas-microsoft-com:office:office": "o",
}
# Дополнения, содержимое которых здесь понятно; у остальных читается запасной вариант файла:
# у рисунка пером (`wpi`, в том числе подписи от руки) там готовая картинка.
_KNOWN_EXTENSIONS: Final = frozenset(
    {"wps", "wpg", "wpc", "wp14", "w14", "w15", "a14", "x14", "x15", "cx", "cx1", "cx2"}
)


class BrokenPartError(Exception):
    """Части нет, она не XML, с DTD или вложена глубже, чем бывает у документа."""


class TooBigError(Exception):
    """Содержимого больше, чем помещается в просмотр."""


@dataclass(frozen=True, slots=True)
class Link:
    """Связь части: последнее слово типа («header», «chart») и имя части-цели."""

    kind: str
    target: str


class OfficeParts:
    """Открытый пакет. Имена частей — без учёта регистра, как в самом формате."""

    def __init__(self, archive: zipfile.ZipFile) -> None:
        self._archive = archive
        self._parts = package_parts(archive)
        self._left = READ_MAX_BYTES
        self._elements = MAX_ELEMENTS
        self._links: dict[str, dict[str, Link]] = {}

    def main(self) -> str:
        """Главная часть: сам документ или книга."""
        for link in self.links("").values():
            if link.kind == "officeDocument" and link.target in self._parts:
                return link.target
        raise BrokenPartError("no main part")

    def links(self, part: str) -> dict[str, Link]:
        """Связи части по id; связей нет — пусто."""
        if part not in self._links:
            self._links[part] = self._read_links(part)
        return self._links[part]

    def _read_links(self, part: str) -> dict[str, Link]:
        folder, name = posixpath.split(part)
        rels = posixpath.join(folder, "_rels", f"{name}.rels")
        if rels not in self._parts:
            return {}
        found: dict[str, Link] = {}
        for item in self.tree(rels):
            if item.tag == "rel:Relationship" and item.get("TargetMode") != "External":
                kind = item.get("Type", "").rpartition("/")[2]
                target = resolve_target(folder, item.get("Target", ""))
                found[item.get("Id", "")] = Link(kind, target)
        return found

    def related(self, part: str, kind: str) -> str | None:
        """Первая существующая часть, на которую `part` ссылается связью `kind`."""
        targets = (link.target for link in self.links(part).values() if link.kind == kind)
        return next((target for target in targets if target in self._parts), None)

    def read(self, part: str, max_bytes: int) -> bytes | None:
        """Байты части (картинки); нет её или больше `max_bytes` — None."""
        info = self._parts.get(part)
        if info is None or info.file_size > max_bytes:
            return None
        self._take(info.file_size)
        return self._archive.read(info)

    def tree(self, part: str) -> Element:
        """Часть деревом: глубина ограничена, поэтому обходить его рекурсией безопасно."""
        builder = TreeBuilder()  # noqa: S314 — разбирает expat без DTD (`xml_parser`)
        self.stream(
            part,
            lambda name, attrs: builder.start(name, attrs),
            lambda name: builder.end(name),
            builder.data,
        )
        return builder.close()

    def stream(
        self,
        part: str,
        start: Callable[[str, dict[str, str]], object],
        end: Callable[[str], object],
        chars: Callable[[str], object],
    ) -> None:
        """Потоковый разбор части с пределами: лист книги в дерево не складывается."""
        info = self._parts.get(part)
        if info is None:
            raise BrokenPartError("missing part")
        depth = 0

        def on_start(name: str, attrs: dict[str, str]) -> None:
            nonlocal depth
            depth += 1
            self._elements -= 1
            if depth > MAX_DEPTH:
                raise BrokenPartError("nested too deep")
            if self._elements < 0:
                raise TooBigError("too many elements")
            start(_short(name), {_short(key): value for key, value in attrs.items()})

        def on_end(name: str) -> None:
            nonlocal depth
            depth -= 1
            end(_short(name))

        parser = xml_parser()
        parser.buffer_text = True
        parser.StartElementHandler = on_start
        parser.EndElementHandler = on_end
        parser.CharacterDataHandler = chars
        with self._archive.open(info) as stream:
            while chunk := stream.read(_CHUNK):
                self._take(len(chunk))
                parser.Parse(chunk, False)
        parser.Parse(b"", True)

    def _take(self, size: int) -> None:
        self._left -= size
        if self._left < 0:
            raise TooBigError("unpacked over the ceiling")


def _short(name: str) -> str:
    namespace, _, local = name.rpartition(" ")
    return f"{_PREFIXES.get(namespace, '?')}:{local}" if namespace else local


def is_on(element: Element | None) -> bool | None:
    """Свойство-переключатель Word (`<w:b/>`, `<w:b w:val="0"/>`); его нет — None."""
    if element is None:
        return None
    return element.get("w:val", "1").lower() not in {"0", "false", "off"}


def number(value: str | None, default: int = 0) -> int:
    """Целое из атрибута; пусто или не число — `default`."""
    try:
        return int(value) if value else default
    except ValueError:
        return default


def alternative(node: Element) -> Element | None:
    """Ветка `mc:AlternateContent`: одно и то же файл несёт дважды — новым способом и запасным."""
    for choice in node.findall("mc:Choice"):
        if set(choice.get("Requires", "").split()) <= _KNOWN_EXTENSIONS:
            return choice
    return node.find("mc:Fallback")
