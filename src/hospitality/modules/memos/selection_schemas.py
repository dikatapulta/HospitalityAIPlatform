"""Выгрузка архива за период с отбором (spec 0088 §3.1, #1396) — схема на границе.

Отдельно от `schemas.py` (R-3). Отбор — даты отеля «с — по» включительно, служба автора,
вид записки и статус; пустое поле — без отбора. Подтверждаемое скачивания и строка журнала
выгрузок строятся из этой схемы (`codec.selection_subject`), поэтому она неизменяемая.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from hospitality.modules.memos.models import MemoStatus
from hospitality.platform.config_values import CATEGORY_KEY_PATTERN

# «Свободная форма» в отборе вида: у такой записки шаблона нет. Ключ шаблона начинается
# с буквы (`memo_config.MemoTemplate`), поэтому с ним «-» не совпадёт.
FREE_FORM_TEMPLATE: Final = "-"
# Статусы завершённой записки (`access.archived_at`) — только их предлагает отбор.
COMPLETED_STATUSES: Final = (
    MemoStatus.APPROVED,
    MemoStatus.REJECTED,
    MemoStatus.RETURNED,
    MemoStatus.WITHDRAWN,
    MemoStatus.ISSUED,
)
# Файл собирается в памяти процесса (§5): месяц пилота — десятки МБ вложений, выгрузка
# за год без предела уронила бы сервер. Больше — отказ до подтверждения (spec 0088 §3.1).
MAX_SELECTION_ATTACHMENT_BYTES: Final = 200 * 1024 * 1024

EARLIEST_START: Final = date(2020, 1, 1)

_ServiceKey = Annotated[str, StringConstraints(pattern=CATEGORY_KEY_PATTERN.pattern, max_length=63)]
_TemplateKey = Annotated[str, StringConstraints(pattern=r"^(-|[a-z][a-z0-9_]{0,39})$")]


class ArchiveSelection(BaseModel):
    """Что выгрузить: завершённые с `start` по `end` (даты отеля, включительно) и отбор."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start: date
    end: date
    service_key: _ServiceKey | None = None
    # Ключ шаблона или `FREE_FORM_TEMPLATE`.
    template_key: _TemplateKey | None = None
    status: MemoStatus | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        # Записок раньше платформы нет; год 1 уронил бы перевод полуночи в UTC.
        if self.start < EARLIEST_START:
            raise ValueError("start is too early")
        if self.end < self.start:
            raise ValueError("end is before start")
        if self.status is not None and self.status not in COMPLETED_STATUSES:
            raise ValueError("status of an unfinished memo")
        return self
