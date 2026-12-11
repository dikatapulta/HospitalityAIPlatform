"""Схемы редакций и доработки записки о возврате депозита (spec 0095 §5, #1397): ввод поручения,
правки и чтение для карточки. Отдельно от `schemas.py` (R-3).

Поправка слова основателя 10.12 (комментарий в #1397): доработку поручают нескольким, правит
один — замок «Взять на правку», остальные пишут примечания.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from hospitality.modules.memos.ack_schemas import ProofRead
from hospitality.modules.memos.deposit_schemas import DepositFields, DepositRecord
from hospitality.platform.staff_confirm import ConfirmationMethod

# Исполнителей одной доработки — защита от ошибки, а не правило отеля.
MAX_REVISION_ASSIGNEES: Final = 10
REVISION_NOTE_MAX_CHARS: Final = 1000
_BODY_MAX_CHARS: Final = 6000  # как у текста записки (`schemas.BODY_MAX_CHARS`)

_Note = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=REVISION_NOTE_MAX_CHARS),
]
_Body = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=_BODY_MAX_CHARS)
]


class RevisionAssignment(BaseModel):
    """«Поручить доработку»: кому (галочками, одному или нескольким) и «Что исправить»."""

    model_config = ConfigDict(frozen=True)

    assignee_ids: tuple[uuid.UUID, ...] = Field(min_length=1, max_length=MAX_REVISION_ASSIGNEES)
    note: _Note

    @field_validator("assignee_ids")
    @classmethod
    def _listed_once(cls, value: tuple[uuid.UUID, ...]) -> tuple[uuid.UUID, ...]:
        if len(set(value)) != len(value):
            raise ValueError("listed twice")
        return value


class RevisionNoteInput(BaseModel):
    """Примечание к доработке: не подпись, без подтверждения."""

    model_config = ConfigDict(frozen=True)

    text: _Note


class RevisionDraft(BaseModel):
    """Новая редакция — «Сохранить редакцию» (правит сам) или «Сдать доработку»: текст и поля.
    `base_revision` — номер редакции, открытой правившим: появилась новая — отказ, чужая правка
    молча не теряется."""

    model_config = ConfigDict(frozen=True)

    base_revision: int = Field(ge=1)
    body: _Body
    deposit: DepositFields


class RevisionNoteRead(BaseModel):
    author_id: uuid.UUID
    text: str
    created_at: datetime


class RevisionTaskRead(BaseModel):
    """Открытая доработка: кто поручил, что исправить, кому, и кто сейчас правит."""

    assigned_by_id: uuid.UUID
    note: str
    assigned_at: datetime
    assignee_ids: list[uuid.UUID]
    editor_id: uuid.UUID | None
    locked_at: datetime | None


class MemoRevisionRead(ProofRead):
    """Редакция записки (§5–§6): текст и поля целиком, кто правил, по чьему поручению и что
    поручили исправить, его подтверждение. Редакция 1 — отправка автора: подтверждения у неё
    здесь нет (`proof_status` None), оно — строка автора в листе подписей."""

    number: int
    body: str
    deposit: DepositRecord | None
    editor_id: uuid.UUID
    assigned_by_id: uuid.UUID | None = None
    note: str | None = None
    edited_at: datetime | None
    method: ConfirmationMethod | None = None
    editor_name: str | None = None
    editor_job_title: str | None = None


class RevisionSaved(BaseModel):
    """Итог новой редакции — кому пуш: поручившему «Доработка сдана», подписавшим раньше —
    «внесены изменения» (§5)."""

    number: int
    assigned_by_id: uuid.UUID | None
    signed_before_ids: list[uuid.UUID]
