"""Знак отеля в кабинете персонала, иконка приложения и фон на телефоне (spec 0115): выбор отеля.

Поле `TenantConfig.cabinet_mark`; отдельный файл, как `guest_chat_look.py`. Здесь — форма
выбора и цвета фона; картинки собирает `file_icons.py` в песочнице, показывает кабинет
(`staff_portal/cabinet_mark.py`). Со знаком гостевого чата (`guest_chat_look`) и логотипом
бумаг (`document_logo_file_id`) не связан: у каждого своё место и своя картинка.

Источник — карточка кабинета, не файл профиля: онбординг переносит прежнее значение
(`tools/onboard_tenant.build_config`).
"""

from __future__ import annotations

import uuid
from typing import Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Фон иконки: белый — умолчание (слово основателя 24.12), остальные — палитра кабинета.
CabinetMarkBackground = Literal["white", "sky", "sand", "navy"]
BACKGROUND_COLORS: Final[dict[CabinetMarkBackground, str]] = {
    "white": "#ffffff",
    "sky": "#dbe8f4",
    "sand": "#f2e4bd",
    "navy": "#0c1625",
}
# Фон кабинета на телефоне (spec 0115 §8, #1793) — поле `TenantConfig.cabinet_phone_background`:
# «Узор» — умолчание, рисунок города подходит не каждому отелю.
CabinetPhoneBackground = Literal["pattern", "almaty"]
# Подпись под иконкой: длиннее iPhone обрезает многоточием.
APP_NAME_MAX_LENGTH: Final = 12


class CabinetIcons(BaseModel):
    """Готовые иконки — строки `uploaded_files` назначения `cabinet_mark`, PNG."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    apple: uuid.UUID
    small: uuid.UUID
    large: uuid.UUID
    maskable: uuid.UUID

    @property
    def file_ids(self) -> tuple[uuid.UUID, ...]:
        return (self.apple, self.small, self.large, self.maskable)


class CabinetMark(BaseModel):
    """Знак, фон и подпись; умолчание — знака нет: буква в шапке, общая иконка, «Кабинет»."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Картинка отеля как загружена (WebP): из неё иконки собираются заново при смене фона.
    sign_file_id: uuid.UUID | None = None
    icons: CabinetIcons | None = None
    background: CabinetMarkBackground = "white"
    app_name: str | None = Field(default=None, min_length=1, max_length=APP_NAME_MAX_LENGTH)

    @model_validator(mode="after")
    def _sign_and_icons_go_together(self) -> Self:
        if (self.sign_file_id is None) != (self.icons is None):
            raise ValueError("a cabinet sign and its icons are set and removed together")
        return self

    @property
    def is_default(self) -> bool:
        """Ни знака, ни подписи — страницам хватает общей иконки и манифеста."""
        return self.icons is None and self.app_name is None

    @property
    def file_ids(self) -> tuple[uuid.UUID, ...]:
        """Все файлы знака: их удаляет замена."""
        if self.sign_file_id is None or self.icons is None:
            return ()
        return (self.sign_file_id, *self.icons.file_ids)
