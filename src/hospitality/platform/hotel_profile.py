"""Кто и где отель — под-схемы конфига тенанта из файла профиля отеля (§6).

Город и страна (`HotelProfile`), юрлица отеля — собственник данных гостей
(`DataOwner`) и исполнитель в АВР (`ActExecutor`), город погоды консьержа
(`ConciergeCity`). Отдельный файл, а не ещё четыре класса в схеме конфига: та за
границей R-3 (#340). Снаружи их берут из `config.py` — он реэкспортирует.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class HotelProfile(BaseModel):
    """Профиль отеля — описательная часть конфигурации (§6).

    Phase 0 — минимум для демо-тенанта; адрес, контакты и прочее добавляются
    необязательными полями по мере надобности (эволюция схемы — шапка `config.py`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    city: str = Field(min_length=1, max_length=100)
    # ISO 3166-1 alpha-2: "KZ", а не "Казахстан" — коды не требуют перевода.
    country_code: str = Field(pattern=r"^[A-Z]{2}$")


class ActExecutor(BaseModel):
    """Исполнитель в черновике АВР — юрлицо отеля (spec 0086 Р-4).

    Поля формы Р-1: «полное наименование, адрес, данные о средствах связи» и
    ИИН/БИН. Источник — файл профиля отеля при онбординге.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=300)
    bin_iin: str = Field(pattern=r"^[0-9]{12}$")
    address: str = Field(min_length=1, max_length=300)
    contact: str = Field(default="", max_length=100)


class ConciergeCity(BaseModel):
    """Город отеля для погоды консьержа (spec 0084 Р-4): имя в блоке хода и точка прогноза.

    Координаты — центр города или сам отель; адаптер округлит их до 4 знаков.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=100)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)


class DataOwner(BaseModel):
    """Собственник базы данных гостей — юрлицо отеля (spec 0029 §11).

    Наименование и БИН/ИИН собственника — обязательная часть согласия гостя
    (Закон РК № 94-V, ст. 8 п. 4 пп. 1): страница политики отеля подставляет их
    в §1. Значение ПУБЛИКУЕТСЯ на странице без входа. Источник — файл профиля
    отеля при онбординге.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=300)
    bin_iin: str = Field(pattern=r"^[0-9]{12}$")
