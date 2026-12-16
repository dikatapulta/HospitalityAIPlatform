"""Бюджеты подразделений: настройки отеля (spec 0093 §2, §9, #1317).

Данные тенанта (P-11, NG-7): вид периода, переход неистраченного, пороги предупреждений и
что делать с превышением. Поле `TenantConfig.budgets` и флаг раздела `budgets_enabled`;
отдельный файл, а не ещё один класс в `config.py`: тот за границей R-3 (как `memo_config.py`).
Умолчания — таблица §9, принятая основателем 16.12 («делаем по умолчаниям»). Онбординг оба
поля переносит из прежнего конфига (`tools/onboard_tenant.build_config`, класс #177).
"""

from __future__ import annotations

import enum
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_ALERT_THRESHOLDS: Final = 3
DEFAULT_ALERT_THRESHOLDS: Final = (80, 100)


class BudgetPeriod(enum.StrEnum):
    """На какой срок выделяется лимит; период — дата его первого дня (§3)."""

    MONTH = "month"
    QUARTER = "quarter"
    YEAR = "year"


class BudgetOverrun(enum.StrEnum):
    """Превышение лимита (§4): предупредить или требовать подпись контролёра."""

    WARN = "warn"
    CONTROLLER = "controller"


class BudgetSettings(BaseModel):
    """Настройки бюджетов отеля (§2): каждое — решение руководства, а не код (§9)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    period: BudgetPeriod = BudgetPeriod.MONTH
    # Неистраченное переходит на следующий период внутри года; на новый год — нет.
    carry_over: bool = True
    # До трёх порогов «израсходовано» в процентах, по возрастанию (§5, PR 4 серии).
    alert_thresholds: tuple[int, ...] = Field(
        default=DEFAULT_ALERT_THRESHOLDS, min_length=1, max_length=MAX_ALERT_THRESHOLDS
    )
    overrun: BudgetOverrun = BudgetOverrun.WARN

    @field_validator("alert_thresholds")
    @classmethod
    def _thresholds_ascending(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if any(not 1 <= threshold <= 200 for threshold in value):
            raise ValueError("alert thresholds are percentages from 1 to 200")
        if list(value) != sorted(set(value)):
            raise ValueError("alert thresholds must be strictly ascending")
        return value
