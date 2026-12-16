"""Room service отеля в конфиге тенанта (spec 0038 Р-10): флаг, валюта, языки, каталоги.

Поле `TenantConfig.room_service`; отдельный файл, а не ещё один класс в схеме
конфига: та за границей R-3 (#340). Снаружи всё это берут из `config.py` — он
реэкспортирует.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hospitality.platform.config_values import (
    CATEGORY_KEY_PATTERN,
    LOCALIZED_TEXT_LANGUAGES,
    LocalizedText,
)

# Потолок сервисного сбора room service, % (spec 0038 §3): больше — опечатка.
MAX_ROOM_SERVICE_CHARGE_PERCENT: Final = 30

# Каталоги room service (spec 0038 Р-1): ресторан и магазин отеля. Те же
# значения — `Catalog` модуля `room_service` (kernel его не импортирует, R-5;
# расхождение ловит тест модуля).
RoomServiceCatalogKey = Literal["restaurant", "shop"]


class RoomServiceCatalogConfig(BaseModel):
    """Каталог room service у отеля (spec 0038 Р-10): служба, сбор, заметка о доставке.

    Сбор — условие договора с отелем, а не строка меню: его задаёт оператор в
    файле профиля, а не служба в кабинете. Служба — ключ категории заявок: в неё
    уходит заказ (PR 5); что такая категория у отеля есть, проверяет онбординг.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    category_key: str = Field(pattern=CATEGORY_KEY_PATTERN.pattern, max_length=63)
    service_charge_percent: Decimal = Field(
        ge=0, le=MAX_ROOM_SERVICE_CHARGE_PERCENT, decimal_places=2
    )
    # «Готовим после оплаты, 30–40 мин» — под вкладкой каталога у гостя.
    delivery_note: LocalizedText | None = None


class RoomServiceConfig(BaseModel):
    """Room service отеля (spec 0038 Р-10): флаг, валюта, языки, каталоги.

    `enabled=False` — маршрутов гостя нет (404), кнопки в чате и пункта меню
    кабинета нет. «Принимаем заказы» сюда не входит: это строка БД модуля на
    каталог, её переключают службы каждый вечер.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    currency: Literal["KZT"] = "KZT"
    # Языки страницы гостя и полей панели; `en` обязателен и первый (Р-6).
    languages: tuple[str, ...] = LOCALIZED_TEXT_LANGUAGES
    catalogs: dict[RoomServiceCatalogKey, RoomServiceCatalogConfig]

    @field_validator("languages")
    @classmethod
    def _languages_must_start_with_english(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or value[0] != "en":
            raise ValueError(f"room service languages must start with 'en': {value!r}")
        unknown = [language for language in value if language not in LOCALIZED_TEXT_LANGUAGES]
        if unknown:
            raise ValueError(f"unsupported room service languages: {unknown!r}")
        if len(set(value)) != len(value):
            raise ValueError(f"duplicate room service languages: {value!r}")
        return value
