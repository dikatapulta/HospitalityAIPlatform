"""Служебные записки: шаблон «Возврат депозита за банкет» — настройка отеля (spec 0095 §3, #1397).

Данные тенанта (P-11, NG-7): заготовка, правила удержания по инструкции отеля и люди на шагах
«Проверка → Решение → На исполнение». Порядок шагов — в коде модуля `memos`, а не здесь: маршрут
настройкой у любого шаблона — «процессы конфигурацией» (NG-8). Числа пилотного отеля в
репозиторий не пишутся — их вносит менеджер. Поля `TenantConfig.memo_deposit_refund_enabled` и
`memo_deposit_refund`; онбординг переносит оба (класс #177).
"""

from __future__ import annotations

import uuid
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Ключ шаблона в `memos.template_key`; в `memo_templates` он занят (`memo_config`).
DEPOSIT_REFUND_TEMPLATE_KEY: Final = "deposit_refund"
MAX_DEPOSIT_TIERS: Final = 10
MAX_DEPOSIT_TIER_DAYS: Final = 365
MAX_DEPOSIT_STEP_PEOPLE: Final = 5
MAX_DEPOSIT_TITLE_CHARS: Final = 120
MAX_DEPOSIT_BODY_CHARS: Final = 2000
DEFAULT_DEPOSIT_REFUND_TITLE: Final = "Возврат депозита за банкет"
# «Без номера карты» — записка не место для данных карты (NG-3); номер, вписанный всё же,
# модуль маскирует до шифрования.
DEFAULT_DEPOSIT_REFUND_BODY: Final = (
    "Заказчик: …\nМероприятие, номер договора или заказа: …\nПричина отмены: …\n"
    "Куда вернуть (способ, без номера карты): …"
)


class DepositTier(BaseModel):
    """Правило инструкции отеля: отмена за `within_days` дней и меньше до мероприятия —
    удержать `percent` % предоплаты."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    within_days: int = Field(ge=0, le=MAX_DEPOSIT_TIER_DAYS)
    percent: int = Field(ge=1, le=100)


def _listed_once(value: tuple[uuid.UUID, ...]) -> tuple[uuid.UUID, ...]:
    if len(set(value)) != len(value):
        raise ValueError("listed twice")
    return value


class DepositRefundTemplate(BaseModel):
    """Настройка шаблона (§3): заготовка, правила и люди на шагах. Один человек может
    стоять на двух шагах; на шаге «Решение» — ровно один. Действующие ли это сотрудники,
    проверяет отправка записки (ERR-PLATFORM-002 `not_a_member`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = Field(
        default=DEFAULT_DEPOSIT_REFUND_TITLE, min_length=1, max_length=MAX_DEPOSIT_TITLE_CHARS
    )
    body: str = Field(
        default=DEFAULT_DEPOSIT_REFUND_BODY, min_length=1, max_length=MAX_DEPOSIT_BODY_CHARS
    )
    tiers: tuple[DepositTier, ...] = Field(default=(), max_length=MAX_DEPOSIT_TIERS)
    check_ids: tuple[uuid.UUID, ...] = Field(min_length=1, max_length=MAX_DEPOSIT_STEP_PEOPLE)
    decider_id: uuid.UUID
    execute_ids: tuple[uuid.UUID, ...] = Field(min_length=1, max_length=MAX_DEPOSIT_STEP_PEOPLE)

    @field_validator("tiers")
    @classmethod
    def _tiers_must_be_monotonic(cls, value: tuple[DepositTier, ...]) -> tuple[DepositTier, ...]:
        """По сроку, ближние первыми: сроки не повторяются, ближе к мероприятию — процент
        не меньше."""
        tiers = tuple(sorted(value, key=lambda tier: tier.within_days))
        for nearer, farther in zip(tiers, tiers[1:], strict=False):
            if nearer.within_days == farther.within_days:
                raise ValueError("duplicate within_days")
            if nearer.percent < farther.percent:
                raise ValueError("percent must not grow farther from the event")
        return tiers

    @field_validator("check_ids", "execute_ids")
    @classmethod
    def _people_listed_once(cls, value: tuple[uuid.UUID, ...]) -> tuple[uuid.UUID, ...]:
        return _listed_once(value)
