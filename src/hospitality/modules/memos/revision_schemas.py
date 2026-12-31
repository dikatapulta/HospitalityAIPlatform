"""Схемы редакций и доработки записки (spec 0095 §5, #1397, #1957): ввод поручения, правки и
чтение для карточки. Отдельно от `schemas.py` (R-3).

Слово основателя 11.12 (комментарий в #1397, «Цепочкой, вместо «замка»»): доработку поручают
исполнителям по очереди, у каждого своё «Что исправить»; правит тот, чья очередь, остальные пишут
примечания.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from hospitality.modules.memos.ack_schemas import ProofRead
from hospitality.modules.memos.attachment_schemas import MAX_ATTACHMENTS, MemoAttachmentRead
from hospitality.modules.memos.deposit_schemas import DepositFields, DepositRecord
from hospitality.platform.staff_confirm import ConfirmationMethod

# Исполнителей одной доработки — защита от ошибки, а не правило отеля.
MAX_REVISION_ASSIGNEES: Final = 10
REVISION_NOTE_MAX_CHARS: Final = 1000
_BODY_MAX_CHARS: Final = 6000  # как у текста записки (`schemas.BODY_MAX_CHARS`)
_TITLE_MAX_CHARS: Final = 200  # как у заголовка записки (`schemas.TITLE_MAX_CHARS`)

_Note = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=REVISION_NOTE_MAX_CHARS),
]
_Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=_TITLE_MAX_CHARS)
]
_Body = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=_BODY_MAX_CHARS)
]


class RevisionStepInput(BaseModel):
    """Исполнитель в «Поручить доработку»: кому и что исправить именно ему."""

    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    note: _Note


class RevisionAssignment(BaseModel):
    """«Поручить доработку»: исполнители в порядке цепочки — первый правит первым."""

    model_config = ConfigDict(frozen=True)

    steps: tuple[RevisionStepInput, ...] = Field(min_length=1, max_length=MAX_REVISION_ASSIGNEES)

    @field_validator("steps")
    @classmethod
    def _listed_once(cls, value: tuple[RevisionStepInput, ...]) -> tuple[RevisionStepInput, ...]:
        if len({step.user_id for step in value}) != len(value):
            raise ValueError("listed twice")
        return value


class RevisionNoteInput(BaseModel):
    """Примечание к доработке: не подпись, без подтверждения."""

    model_config = ConfigDict(frozen=True)

    text: _Note


class RevisionDraft(BaseModel):
    """Новая редакция — «Сохранить редакцию» (правит сам), «Готово — передать дальше» или «Сдать
    доработку» (исполнитель, чья очередь): заголовок, текст, вложения; у «Возврата депозита» —
    ещё поля. `base_revision` — номер редакции, открытой правившим: появилась новая — отказ,
    чужая правка молча не теряется. Без `title` и `attachment_ids` заголовок и вложения прежние;
    `attachment_ids` — «Приложения» новой редакции целиком, по порядку (§5.2)."""

    model_config = ConfigDict(frozen=True)

    base_revision: int = Field(ge=1)
    title: _Title | None = None
    body: _Body
    deposit: DepositFields | None = None
    attachment_ids: tuple[uuid.UUID, ...] | None = Field(default=None, max_length=MAX_ATTACHMENTS)

    @field_validator("attachment_ids")
    @classmethod
    def _attached_once(cls, value: tuple[uuid.UUID, ...] | None) -> tuple[uuid.UUID, ...] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("listed twice")
        return value


class RevisionNoteRead(BaseModel):
    author_id: uuid.UUID
    text: str
    created_at: datetime


class RevisionStepRead(BaseModel):
    """Исполнитель в цепочке: очередь, своё «Что исправить», когда сдал и какую редакцию;
    `done_at` без `revision` — его пропустил поручивший."""

    user_id: uuid.UUID
    position: int
    note: str
    done_at: datetime | None
    revision: int | None


class RevisionTaskRead(BaseModel):
    """Открытая доработка: кто поручил и когда, цепочка по очереди, чья очередь и с какого
    времени. Задания видят все участники доработки — свои и чужие."""

    assigned_by_id: uuid.UUID
    assigned_at: datetime
    steps: list[RevisionStepRead]
    editor_id: uuid.UUID
    turn_since: datetime


class MemoRevisionRead(ProofRead):
    """Редакция записки (§5–§6): заголовок, текст, поля и вложения целиком, кто правил, по чьему
    поручению и что поручили исправить, его подтверждение. Редакция 1 — отправка автора:
    подтверждения у неё здесь нет (`proof_status` None), оно — строка автора в листе подписей."""

    number: int
    title: str
    body: str
    deposit: DepositRecord | None
    attachments: list[MemoAttachmentRead] = []
    editor_id: uuid.UUID
    assigned_by_id: uuid.UUID | None = None
    note: str | None = None
    edited_at: datetime | None
    method: ConfirmationMethod | None = None
    editor_name: str | None = None
    editor_job_title: str | None = None


class RevisionApprovalRead(ProofRead):
    """Подтверждение редакции утверждающим, подписавшим раньше (§5.2): с какого времени его ждут
    и когда подтвердил; ещё нет — `signed_at` None."""

    user_id: uuid.UUID
    revision: int
    requested_at: datetime
    signed_at: datetime | None
    method: ConfirmationMethod | None = None
    signer_name: str | None = None
    signer_job_title: str | None = None


class RevisionSaved(BaseModel):
    """Итог новой редакции — кому пуш (§5, §8): следующему в цепочке — «Вам поручена
    доработка», поручившему, если редакция закрыла доработку, — «Доработка сдана», утверждающим,
    подписавшим раньше (`approver_ids`), — «посмотрите и подтвердите», остальным подписавшим —
    «внесены изменения» с редакцией, под которой осталась подпись (`signed_before`: кто — номер)."""

    number: int
    handed_to_id: uuid.UUID | None = None
    submitted_to_id: uuid.UUID | None = None
    signed_before: dict[uuid.UUID, int]
    approver_ids: list[uuid.UUID] = []
