"""Схема вложения записки на границе (spec 0077 §5.2, R-6) — отдельно от `schemas.py`:
тот у предела длины файла (R-3)."""

from __future__ import annotations

import uuid
from typing import Final

from pydantic import BaseModel

MAX_ATTACHMENTS: Final = 5


class MemoAttachmentRead(BaseModel):
    """Вложение на карточке, в печати и в архиве: место в «Приложениях», имя, тип,
    размер и SHA-256 — от байтов, прочитанных из хранилища при сборке карточки: ровно
    то, что входит в подписываемое содержимое (`codec.content_parts`)."""

    id: uuid.UUID
    position: int
    name: str
    content_type: str
    size_bytes: int
    sha256: str
