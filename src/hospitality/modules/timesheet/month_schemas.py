"""Схемы границ исправлений дня и месяца табеля (P-7; spec 0096 §6, #1477)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from typing import Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.timesheet.days import MAX_LIST_DAYS
from hospitality.modules.timesheet.month_models import CorrectionKind, PeriodStatus
from hospitality.modules.timesheet.schemas import MINUTES_PER_DAY, ShiftSpec
from hospitality.platform.timesheet_config import MAX_REASON_CHARS
from hospitality.shared.ports.time_clock import ClockDirection

MAX_COMMENT_CHARS: Final = 1000
# Причина повторного открытия месяца — свободный текст ведущего.
MAX_REOPEN_REASON_CHARS: Final = 500

# Какие поля несёт каждый вид исправления; остальные обязаны быть пусты.
_FIELDS: Final = {
    CorrectionKind.TIME: frozenset({"came", "left"}),
    CorrectionKind.ABSENCE: frozenset({"code"}),
    CorrectionKind.OVERTIME: frozenset({"minutes"}),
    CorrectionKind.SHIFT: frozenset({"shift"}),
    CorrectionKind.AS_SCHEDULED: frozenset[str](),
    CorrectionKind.RESET: frozenset[str](),
}


class CorrectionCreate(BaseModel):
    """«Исправить день»: вид, значения вида, причина из списка отеля, комментарий.

    Дни — `work_date`, у отсутствия ещё «По» (`date_to`). Время прихода и ухода, смена —
    местное время отеля; «Ушёл» не позже «Пришёл» — уход на следующие сутки (ночная смена).
    Причину из списка, код отсутствия и комментарий при «Другое» проверяет модуль по
    настройке отеля (ERR-TIMESHEET-003).
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    employee_id: uuid.UUID
    kind: CorrectionKind
    work_date: date
    date_to: date | None = None
    came: time | None = None
    left: time | None = None
    code: str | None = Field(default=None, min_length=1, max_length=4)
    minutes: int | None = Field(default=None, ge=1, le=MINUTES_PER_DAY)
    shift: ShiftSpec | None = None
    reason: str = Field(min_length=1, max_length=MAX_REASON_CHARS)
    comment: str | None = Field(default=None, max_length=MAX_COMMENT_CHARS)

    @model_validator(mode="after")
    def _fields_match_kind(self) -> Self:
        names = ("came", "left", "code", "minutes", "shift")
        given = {name for name in names if getattr(self, name) is not None}
        if given != _FIELDS[self.kind]:
            raise ValueError(f"{self.kind.value} correction takes {sorted(_FIELDS[self.kind])}")
        if self.date_to is not None and self.kind is not CorrectionKind.ABSENCE:
            raise ValueError("only an absence spans several days")
        last = self.date_to or self.work_date
        if not 0 <= (last - self.work_date).days < MAX_LIST_DAYS:
            raise ValueError(f"absence spans 1..{MAX_LIST_DAYS} days")
        for moment in (self.came, self.left):
            if moment is not None and (moment.second or moment.microsecond or moment.tzinfo):
                raise ValueError("time is local HH:MM")
        if self.came is not None and self.came == self.left:
            raise ValueError("came and left are the same minute")
        if self.comment == "":
            self.comment = None
        return self

    @property
    def last_date(self) -> date:
        return self.date_to or self.work_date


class CorrectionRead(BaseModel):
    """Строка журнала дня: «{когда} · {кто} · {что изменено} · {причина}» (spec 0096 §6)."""

    id: uuid.UUID
    employee_id: uuid.UUID
    date_from: date
    date_to: date
    kind: CorrectionKind
    change: str
    reason: str
    comment: str | None
    created_by_id: uuid.UUID | None
    created_at: datetime


class PunchRead(BaseModel):
    """Отметка в карточке дня: «{время} · {терминал}»."""

    punched_at: datetime
    terminal_key: str
    direction: ClockDirection


class MonthState(BaseModel):
    """Месяц табеля: закрыт ли, кто и когда закрыл или открыл заново, сколько дней ждут решения.

    `ended` — месяц кончился по поясу отеля: закрыть можно только его. `changed_*` — последняя
    строка журнала месяца; у месяца без строк — None.
    """

    month: date
    closed: bool
    ended: bool
    pending_days: int
    changed_at: datetime | None
    changed_by_id: uuid.UUID | None


class PeriodEntry(BaseModel):
    """Строка журнала месяца: закрыт или открыт заново, кем, когда; причина — у открытия."""

    status: PeriodStatus
    actor_user_id: uuid.UUID | None
    at: datetime
    reason: str | None


class PasskeyAnswer(BaseModel):
    """Ответ ключа устройства на окно подтверждения закрытия месяца."""

    challenge_id: str
    credential_json: str


class PasswordAnswer(BaseModel):
    """Пароль кабинета на окно подтверждения; адрес и устройство — для бюджетов входа."""

    challenge_id: str
    password: str
    client_ip: str
    device_token: str | None = None


class ReopenRequest(BaseModel):
    """«Открыть месяц заново» — с причиной: она остаётся в журнале месяца."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=MAX_REOPEN_REASON_CHARS)
