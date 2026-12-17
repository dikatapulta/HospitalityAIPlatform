"""Табель: правила расчёта дня отеля (spec 0096 §5, §9).

Данные тенанта (P-11, NG-7): как считать день, когда повтор отметки — одна отметка, коды дня
под классификатор 1С отеля, причины исправления, пробный месяц, срок хранения. Поле
`TenantConfig.timesheet` и флаг `timesheet_enabled`; отдельный файл, а не ещё один класс
в `config.py`: тот за границей R-3 (как `memo_config.py`). Онбординг оба переносит из
прежнего конфига (`tools/onboard_tenant.build_config`, класс #177): профиль отеля их не несёт.

Умолчания — таблица spec 0096 §9 («вместо вопросов HR и бухгалтерии»): основатель правит их
там, отель — своей настройкой. Числа читает расчёт дня (#1476); здесь — только форма и пределы.
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Табели хранятся 5 лет (spec 0096 §8): меньше закон не позволяет, больше 20 лет — опечатка.
DEFAULT_TIMESHEET_RETENTION_DAYS: Final = 1825
MIN_TIMESHEET_RETENTION_DAYS: Final = 1825
MAX_TIMESHEET_RETENTION_DAYS: Final = 7300
# Ведущих табель в отеле — не больше (spec 0096 §8, §9).
DEFAULT_TIMESHEET_MAX_KEEPERS: Final = 5
MAX_REASON_CHARS: Final = 120
MAX_REASONS: Final = 20
# «Другое» требует комментария (spec 0096 §6) — поэтому в списке оно обязано быть.
OTHER_REASON: Final = "Другое"

# Причины исправления — список, показанный основателю 15.12.2026 (founder-review PR #1474).
DEFAULT_CORRECTION_REASONS: Final = (
    "Забыл(а) отметиться",
    "Терминал не работал или не распознал",
    "Работа вне отеля по поручению",
    "Подмена или изменение графика",
    "Отпросился(лась) с разрешения руководителя",
    "Документ об отсутствии: отпуск, больничный, командировка",
    "Сверхурочная работа по распоряжению",
    "Номер терминала был привязан не к тому работнику",
    OTHER_REASON,
)

_CODE_PATTERN: Final = r"^[A-ZА-ЯЁ0-9]{1,4}$"


class TimesheetCodes(BaseModel):
    """Коды дня табеля — под классификатор «Виды использования рабочего времени» 1С отеля."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    worked: str = Field(default="Я", pattern=_CODE_PATTERN)
    night: str = Field(default="Н", pattern=_CODE_PATTERN)
    weekend_or_holiday: str = Field(default="РВ", pattern=_CODE_PATTERN)
    overtime: str = Field(default="С", pattern=_CODE_PATTERN)
    day_off: str = Field(default="В", pattern=_CODE_PATTERN)
    vacation: str = Field(default="ОТ", pattern=_CODE_PATTERN)
    sick_leave: str = Field(default="Б", pattern=_CODE_PATTERN)
    business_trip: str = Field(default="К", pattern=_CODE_PATTERN)
    unpaid_leave: str = Field(default="А", pattern=_CODE_PATTERN)
    unexplained_absence: str = Field(default="НН", pattern=_CODE_PATTERN)
    truancy: str = Field(default="ПР", pattern=_CODE_PATTERN)
    # Графы формы ручного табеля отеля (#1597): отпуск по уходу за ребёнком и стажировка.
    # Стажировка — отметка дня, а не отсутствие: часы дня она не снимает.
    childcare_leave: str = Field(default="ОЖ", pattern=_CODE_PATTERN)
    internship: str = Field(default="СТ", pattern=_CODE_PATTERN)

    @model_validator(mode="after")
    def _codes_must_differ(self) -> TimesheetCodes:
        codes = list(self.model_dump().values())
        if len(codes) != len(set(codes)):
            raise ValueError("timesheet day codes must differ")
        return self


class TimesheetConfig(BaseModel):
    """Правила табеля отеля; умолчания — spec 0096 §9."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # По графику, если приход и уход в пределах допуска; иначе — по факту (§5 п. 3).
    count_mode: Literal["schedule", "fact"] = "schedule"
    tolerance_minutes: int = Field(default=10, ge=0, le=120)
    # Повтор ближе — одна отметка; разрыв от — новая смена (§5 п. 1).
    duplicate_seconds: int = Field(default=120, ge=0, le=3600)
    session_gap_hours: int = Field(default=6, ge=1, le=24)
    # Смена от стольких часов — «ждёт решения» (§5 п. 4).
    max_session_hours: int = Field(default=16, ge=1, le=48)
    # «Сверх графика» для сведения — от стольких минут (§5 п. 4).
    min_over_schedule_minutes: int = Field(default=15, ge=1, le=240)
    # Перерыв из смены длиннее `break_after_hours`; у смены со своим перерывом — её значение.
    break_minutes: int = Field(default=60, ge=0, le=240)
    break_after_hours: int = Field(default=4, ge=0, le=24)
    rounding_minutes: int = Field(default=1, ge=1, le=60)
    codes: TimesheetCodes = Field(default_factory=TimesheetCodes)
    correction_reasons: tuple[str, ...] = DEFAULT_CORRECTION_REASONS
    # Пробный месяц (§8): табель параллельно с ручным, пометка на экране и в Excel.
    trial: bool = True
    retention_days: int = Field(
        default=DEFAULT_TIMESHEET_RETENTION_DAYS,
        ge=MIN_TIMESHEET_RETENTION_DAYS,
        le=MAX_TIMESHEET_RETENTION_DAYS,
    )
    # Терминал молчит дольше — алерт и плашка (§8).
    silence_minutes: int = Field(default=30, ge=5, le=1440)
    max_keepers: int = Field(default=DEFAULT_TIMESHEET_MAX_KEEPERS, ge=1, le=20)

    @field_validator("correction_reasons")
    @classmethod
    def _reasons_must_be_valid(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not 0 < len(value) <= MAX_REASONS:
            raise ValueError(f"correction_reasons: 1..{MAX_REASONS} items")
        if any(not reason.strip() or len(reason) > MAX_REASON_CHARS for reason in value):
            raise ValueError(f"correction reason must be 1..{MAX_REASON_CHARS} characters")
        if len(set(value)) != len(value):
            raise ValueError("correction reasons must differ")
        if OTHER_REASON not in value:
            raise ValueError(f"correction_reasons must contain {OTHER_REASON!r}")
        return value
