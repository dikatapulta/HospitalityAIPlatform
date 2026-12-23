"""Текст и вложения письма из дерева частей MIME (spec 0100 §3, #1523).

Дерево обходится целиком: почтовые программы кладут файлы на любой уровень (Apple Mail — внутрь
`multipart/alternative`), и файл, который не показали, — потерянный список гостей.

- **Текст** — части `text/plain` и `text/html` без имени файла, по порядку. В `alternative` это
  варианты одного текста: берётся первый непустой `text/plain`, нет его — первый непустой.
- **Вложения** — всё остальное, сначала файлы, затем картинки внутри письма (`related`: подписи
  и логотипы), чтобы они не вытеснили файлы за предел порта. Не вложения: подпись S/MIME или PGP
  и варианты текста, которые раздел не показывает (приглашение календаря в `alternative`).
- Вложений больше предела порта — об этом говорит строка в тексте.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.policy import compat32
from html.parser import HTMLParser
from typing import Final

from hospitality.shared.ports.mailbox import MAX_ATTACHMENTS, MAX_TEXT_LENGTH, MailAttachment

TOO_MANY_FILES_TEXT: Final = (
    f"Вложений в письме больше {MAX_ATTACHMENTS}: остальные — в почте отдела."
)
_SIGNATURES: Final = frozenset(
    {
        "application/pkcs7-signature",
        "application/x-pkcs7-signature",
        "application/pgp-signature",
    }
)
# Разбор этих «кодировок» растёт квадратом длины; почтовые программы текст ими не пишут.
_SLOW_CHARSETS: Final = re.compile(r"puny|idna", re.IGNORECASE)
_BLOCK_TAGS: Final = frozenset({"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "table"})
_HIDDEN_TAGS: Final = frozenset({"script", "style", "title"})
_HEAD_TAGS: Final = _HIDDEN_TAGS | {"head", "html", "meta", "link", "base", "noscript"}


def clean(text: str) -> str:
    """Строка, которую примет база: без нулевых байтов и половинок суррогатных пар."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


class _HtmlText(HTMLParser):
    """Текст письма из HTML: разметка, стили и скрипты — мимо, блоки — с новой строки."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0
        self._head = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # `<head>` без закрывающего тега кончается на первом теге, которому в нём не место.
        self._head = tag == "head" or (self._head and tag in _HEAD_TAGS)
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self._head = False
        elif tag in _HIDDEN_TAGS and self._hidden:
            self._hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden and not self._head:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _HtmlText()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


@dataclass
class _Found:
    text: str = ""
    plain: bool = True
    files: list[EmailMessage] = field(default_factory=list)
    pictures: list[EmailMessage] = field(default_factory=list)


def read_body(message: EmailMessage) -> tuple[str, tuple[MailAttachment, ...]]:
    """Текст письма и вложения — в пределах порта."""
    found = _collect(message, container="", first=True)
    parts = [*found.files, *found.pictures]
    text = clean(found.text[:MAX_TEXT_LENGTH])
    if len(parts) > MAX_ATTACHMENTS:
        room = MAX_TEXT_LENGTH - len(TOO_MANY_FILES_TEXT) - 2
        text = f"{text[:room]}\n\n{TOO_MANY_FILES_TEXT}".strip()
    return text, tuple(_attachment(part) for part in parts[:MAX_ATTACHMENTS])


def _collect(part: EmailMessage, *, container: str, first: bool) -> _Found:
    maintype, subtype = part.get_content_maintype(), part.get_content_subtype()
    if maintype != "multipart":
        return _leaf(part, container=container, first=first)
    if not part.is_multipart():
        # Границы частей нет: сервер отдал письмо куском — показать его как есть.
        return _Found(text=_decoded(part).strip())
    children = [
        _collect(child, container=subtype, first=number == 0)
        for number, child in enumerate(part.iter_parts())
        if isinstance(child, EmailMessage)
    ]
    filled = [child for child in children if child.text]
    if subtype == "alternative":
        filled = [*(child for child in filled if child.plain), *filled][:1]
    return _Found(
        text="\n\n".join(child.text for child in filled),
        plain=all(child.plain for child in filled),
        files=[item for child in children for item in child.files],
        pictures=[item for child in children for item in child.pictures],
    )


def _leaf(part: EmailMessage, *, container: str, first: bool) -> _Found:
    kind = part.get_content_type()
    variant = container == "alternative" and part.get_content_maintype() == "text"
    if not part.is_attachment() and (not part.get_filename() or first or variant):
        if kind == "text/plain":
            return _Found(text=_decoded(part).strip())
        if kind == "text/html":
            return _Found(text=html_to_text(_decoded(part)), plain=False)
        if variant:
            return _Found()
    if kind in _SIGNATURES:
        return _Found()
    if container == "related" and part.get_content_maintype() == "image":
        return _Found(pictures=[part])
    return _Found(files=[part])


def _decoded(part: EmailMessage) -> str:
    payload = part.get_payload(decode=True)
    data = payload if isinstance(payload, bytes) else b""
    charset = part.get_content_charset() or "utf-8"
    if not _SLOW_CHARSETS.search(charset):
        try:
            return data.decode(charset, "replace")
        except (LookupError, ValueError):
            pass
    return data.decode("utf-8", "replace")


def _attachment(part: EmailMessage) -> MailAttachment:
    return MailAttachment(
        filename=clean(part.get_filename() or "") or "attachment",
        content_type=clean(part.get_content_type()),
        data=_data(part),
    )


def _data(part: EmailMessage) -> bytes:
    if part.get_content_maintype() == "message" and part.is_multipart():
        try:
            return part.as_bytes(policy=compat32)
        except Exception:
            # Пересланное письмо не собрать обратно: само письмо из-за него не пропадает,
            # вложение ляжет строкой «отклонено» (пустой файл `store_upload` не берёт).
            return b""
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else b""
