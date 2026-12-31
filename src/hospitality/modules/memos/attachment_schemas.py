"""Схема вложения записки на границе (spec 0077 §5.2, R-6) — отдельно от `schemas.py`:
тот у предела длины файла (R-3)."""

from __future__ import annotations

import uuid
from typing import Final

from pydantic import BaseModel

from hospitality.platform.files import StoredFile

MAX_ATTACHMENTS: Final = 5
# Новых файлов во всех редакциях одной записки (spec 0095 §5.2): карточка читает каждый, чтобы
# сверить сумму с подписанной, — без предела её открытие росло бы с каждой заменой.
MAX_REVISION_FILES: Final = 10
# Вложения всех неотправленных записей автора — черновиков и отозванных черновиков, которые
# ждут срока (§5.2, sec#62): два полных черновика по 5 файлов на 10 МБ.
UNSENT_MAX_BYTES: Final = 100 * 1024 * 1024


class AttachedFile(BaseModel):
    """Только что прикреплённый файл — строка черновика (имя, тип и размер того, что
    сохранило хранилище: у фото — WebP). Суммы нет: её считает каждый расчёт хэша от
    байтов хранилища (`MemoAttachmentRead`)."""

    id: uuid.UUID
    position: int
    name: str
    content_type: str
    size_bytes: int


class StagedFile(BaseModel):
    """Файл, приложенный к ещё не сданной редакции (spec 0095 §5.2), — тому, кто приложил."""

    id: uuid.UUID
    name: str
    size_bytes: int


class MemoAttachmentRead(BaseModel):
    """Вложение на карточке, в печати и в архиве: место в «Приложениях», имя, тип,
    размер и SHA-256 — от байтов, прочитанных из хранилища при сборке карточки: ровно
    то, что входит в подписываемое содержимое (`codec.content_parts`). `position` — место в
    своей редакции, `revision` — с какой редакции файл в записке (spec 0095 §5.2)."""

    id: uuid.UUID
    position: int
    revision: int = 1
    name: str
    content_type: str
    size_bytes: int
    sha256: str


class PrintedAttachment(BaseModel):
    """Файл вложения для печати вместе с запиской: номер записки и место в «Приложениях» —
    отметка «Приложение 1 к записке СЗ-2026/14» на каждом листе (§5.2). `replaced_in` — файл только
    у прежней редакции: с какой его в записке нет (spec 0095 §5.2)."""

    memo_number: str
    position: int
    replaced_in: int | None = None
    file: StoredFile
