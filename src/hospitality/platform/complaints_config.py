"""Настройка жалоб гостей (spec 0119 §4, #1937) — блок `TenantConfig.complaints`.

Данные тенанта (P-11, NG-7): какая служба ведёт дела, какие входы открыты гостю и какие
места отеля есть в QR. Всё рождается выключенным. Пишет `enabled` и `service_key` команда
`tools/complaints.py`; в профиле отеля блока нет — онбординг переносит (класс #177).
Отдельный файл, а не ещё один класс в `config_schema.py` (#340).
"""

from __future__ import annotations

from typing import Final, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hospitality.platform.config_values import CATEGORY_KEY_PATTERN, LocalizedText
from hospitality.platform.staff_services import RECEPTION_SERVICE_KEY

MAX_COMPLAINT_PLACES: Final = 50

# Сроки службы жалоб (spec 0119 §4): «просрочена» и «долго в работе». Ложатся в прежние
# поля заявок — ставит команда включения, если отель не задал своих.
COMPLAINT_REMINDER_MINUTES: Final = 10
COMPLAINT_STALLED_MINUTES: Final = 120


class ComplaintPlace(BaseModel):
    """Место отеля для QR формы: «Лифт», «Ресторан» (номер комнаты — не место)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # С буквы: в ссылке `/c/{отель}/{место}` на том же месте стоит номер комнаты.
    key: str = Field(max_length=32, pattern=r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
    names: LocalizedText


class ComplaintsConfig(BaseModel):
    """`enabled` — дела заводятся; `chat_enabled` и `form_enabled` — входы гостя (PR 3 и 4
    серии), без `enabled` не значат ничего. `service_key` при выключении остаётся: по нему
    доводят открытые дела."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    chat_enabled: bool = False
    form_enabled: bool = False
    # Служба жалоб: её сотрудники и менеджер отеля читают и ведут дела.
    service_key: str | None = Field(
        default=None, pattern=CATEGORY_KEY_PATTERN.pattern, max_length=63
    )
    places: tuple[ComplaintPlace, ...] = Field(default=(), max_length=MAX_COMPLAINT_PLACES)

    @field_validator("service_key")
    @classmethod
    def _service_must_not_be_reception(cls, value: str | None) -> str | None:
        # Ресепшен видит карточки всех служб, а дела — нет: жалуются и на стойку.
        if value == RECEPTION_SERVICE_KEY:
            raise ValueError("complaints.service_key must not be the reception service")
        return value

    @field_validator("places")
    @classmethod
    def _places_must_be_unique(
        cls, value: tuple[ComplaintPlace, ...]
    ) -> tuple[ComplaintPlace, ...]:
        keys = [place.key for place in value]
        if len(set(keys)) != len(keys):
            raise ValueError("complaints.places keys must be unique")
        return value

    @model_validator(mode="after")
    def _enabled_needs_service(self) -> Self:
        if self.enabled and self.service_key is None:
            raise ValueError("complaints.enabled requires complaints.service_key")
        return self
