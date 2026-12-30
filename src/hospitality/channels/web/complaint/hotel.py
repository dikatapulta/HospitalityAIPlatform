"""Где работает форма жалобы и что стоит по её адресу (spec 0119 §6).

Отдельный модуль — чтобы и маршруты формы, и экран кода чата (ссылка «Пожаловаться можно и без
кода»), и листы QR кабинета спрашивали одно и то же без циклического импорта (канон
`documents/hotel.py`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from urllib.parse import quote

from hospitality.platform.complaints_config import ComplaintPlace, ComplaintsConfig
from hospitality.platform.config import (
    TENANT_NOT_CONFIGURED_ERROR_CODE,
    TenantConfig,
    load_tenant_config,
)
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import current_tenant_id

PREFIX: Final = "/c"


@dataclass(frozen=True)
class ComplaintForm:
    """Открытая форма по адресу: комната отеля или место из `complaints.places`."""

    places: tuple[ComplaintPlace, ...]
    room_number: str | None
    place_key: str | None
    reception_phone: str | None
    reception_room_dial: str | None


def form_path(tenant_slug: str, place: str) -> str:
    return f"{PREFIX}/{quote(tenant_slug, safe='')}/{quote(place, safe='')}"


def form_url(tenant_slug: str, place: str) -> str:
    """Полный адрес — содержимое QR."""
    return get_settings().public_base_url.rstrip("/") + form_path(tenant_slug, place)


def form_is_on(complaints: ComplaintsConfig) -> bool:
    """`form_enabled` без `enabled` ничего не значит: дело заводить некуда."""
    return complaints.enabled and complaints.form_enabled


def form_photos_on() -> bool:
    """Фото — там, где контур принимает фото гостя: тот же узел и то же назначение файла."""
    return get_settings().enable_guest_request_photos


async def hotel_config() -> TenantConfig | None:
    """Конфиг отеля внутри `tenant_context`; онбординг не завершён — None."""
    try:
        async with session_scope() as session:
            return await load_tenant_config(session, current_tenant_id())
    except AppError as error:
        if error.code != TENANT_NOT_CONFIGURED_ERROR_CODE:
            raise
        return None


def open_form(config: TenantConfig | None, place: str) -> ComplaintForm | None:
    """Форма по этому адресу; None — выключена либо такой комнаты и такого места у отеля нет.

    Комната — только из списка отеля, а не из проживаний: по ответу не узнать, живёт ли в ней
    кто-нибудь (ADR-039 п. 1).
    """
    if config is None or not form_is_on(config.complaints):
        return None
    place_key = place if any(p.key == place for p in config.complaints.places) else None
    is_room = place_key is None and any(room.number == place for room in config.hotel_rooms)
    if place_key is None and not is_room:
        return None
    return ComplaintForm(
        places=config.complaints.places,
        room_number=place if is_room else None,
        place_key=place_key,
        reception_phone=config.reception_phone,
        reception_room_dial=config.reception_room_dial,
    )
