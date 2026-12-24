"""Знак отеля в кабинете, иконка приложения и фон на телефоне (spec 0115): карточки, правки, голова
страниц.

Выбор — `TenantConfig.cabinet_mark` (`platform/cabinet_mark.py`), файлы — назначение
`cabinet_mark`: картинка отеля и четыре иконки, собранные из неё. Замена — канон
`chat_look.py`: новые файлы в узел → ссылки под блокировкой строки тенанта → удаление
прежних после коммита.

`page_mark` — то, что страница отеля кладёт в контекст как `app_mark`: `layout.html` берёт
оттуда манифест, иконку, подпись и фон телефона, шапка и вход — знак. None — у отеля ничего
не настроено: общая иконка, буква и «Узор», как до spec 0115.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, Final
from urllib.parse import quote

from fastapi import HTTPException

from hospitality.platform import staff_auth
from hospitality.platform.cabinet_mark import (
    APP_NAME_MAX_LENGTH,
    BACKGROUND_COLORS,
    CabinetIcons,
    CabinetMark,
    CabinetMarkBackground,
    CabinetPhoneBackground,
)
from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.platform.files import (
    ERR_FILE_NOT_FOUND,
    FilePurpose,
    StoredFile,
    delete_file,
    read_file,
    store_icons,
    store_upload,
)
from hospitality.platform.models import StaffAction
from hospitality.platform.staff_actions import StaffActionRecord, record_staff_action
from hospitality.platform.staff_auth import StaffContext, StaffHotel
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.queue import hotel_config
from hospitality.staff_portal.rendering import STATIC_ASSETS

logger = get_logger(module=__name__)

BACKGROUND_TITLES: Final[dict[CabinetMarkBackground, str]] = {
    "white": "Белый",
    "sky": "Небесный",
    "sand": "Песочный",
    "navy": "Тёмно-синий",
}
PHONE_BACKGROUND_TITLES: Final[dict[CabinetPhoneBackground, str]] = {
    "pattern": "Узор",
    "almaty": "Алматы",
}
_GENERAL_MANIFEST: Final[dict[str, Any]] = json.loads(STATIC_ASSETS["manifest.webmanifest"].content)
_GENERAL_APP_NAME: Final[str] = _GENERAL_MANIFEST["short_name"]


# --- Страницы: манифест, иконка, знак -----------------------------------------


def page_mark(tenant_slug: str, config: TenantConfig | None) -> dict[str, str | None] | None:
    """Контекст `app_mark` страницы отеля; None — хватает общей иконки, манифеста и «Узора»."""
    if config is None or (
        config.cabinet_mark.is_default and config.cabinet_phone_background == "pattern"
    ):
        return None
    mark = config.cabinet_mark
    icons = mark.icons
    version = manifest_version(tenant_slug, mark)
    return {
        "manifest_url": f"{_base(tenant_slug)}/manifest.webmanifest?v={version}",
        "touch_icon_url": (
            _file_url(tenant_slug, icons.apple) if icons else _static_url("apple-touch-icon.png")
        ),
        "title": mark.app_name or _GENERAL_APP_NAME,
        "sign_url": _file_url(tenant_slug, icons.small) if icons else None,
        "phone_background": config.cabinet_phone_background,
    }


async def hotel_page_mark(hotel: StaffHotel | None) -> dict[str, str | None] | None:
    """То же до входа: конфиг читается по отелю страницы. Отеля нет — общая иконка."""
    if hotel is None:
        return None
    return page_mark(hotel.slug, await hotel_config(hotel.tenant_id))


async def slug_page_mark(tenant_slug: str) -> dict[str, str | None] | None:
    """То же для страниц по ссылке (приглашение, новый пароль): известен код отеля."""
    return await hotel_page_mark(await staff_auth.find_hotel(tenant_slug))


def manifest(tenant_slug: str, mark: CabinetMark) -> dict[str, Any]:
    """Манифест отеля: общий, но со своей подписью и иконками.

    `id`, `start_url` и `scope` — общие: по `id` браузер узнаёт уже поставленное приложение."""
    result = dict(_GENERAL_MANIFEST)
    if mark.app_name is not None:
        result["short_name"] = mark.app_name
        result["name"] = f"{mark.app_name} — кабинет персонала"
    if mark.icons is not None:
        result["icons"] = [
            _manifest_icon(_file_url(tenant_slug, file_id), side, purpose)
            for file_id, side, purpose in (
                (mark.icons.small, 192, "any"),
                (mark.icons.large, 512, "any"),
                (mark.icons.maskable, 512, "maskable"),
            )
        ]
    return result


def manifest_version(tenant_slug: str, mark: CabinetMark) -> str:
    content = json.dumps(manifest(tenant_slug, mark), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(content.encode()).hexdigest()[:8]


async def hotel_mark(tenant_slug: str) -> tuple[StaffHotel, CabinetMark]:
    """Отель и его знак для адресов без сессии; неизвестный отель — 404."""
    hotel = await staff_auth.find_hotel(tenant_slug)
    if hotel is None:
        raise HTTPException(status_code=404)
    config = await hotel_config(hotel.tenant_id)
    return hotel, config.cabinet_mark if config is not None else CabinetMark()


async def read_mark_file(tenant_slug: str, file_id: uuid.UUID) -> StoredFile:
    """Файл знака без сессии (§4): только тот, что стоит сейчас, — иначе адрес выдал бы
    любой файл отеля по id: документ гостя, вложение записки."""
    hotel, mark = await hotel_mark(tenant_slug)
    if file_id not in mark.file_ids:
        raise AppError(code=ERR_FILE_NOT_FOUND, message="File not found", status_code=404)
    with tenant_context(hotel.tenant_id):
        return await read_file(file_id)


# --- Карточка менеджера --------------------------------------------------------


def card_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Карточки «Знак отеля в кабинете» и «Фон кабинета на телефоне» на экране «Шаблоны»
    (`_cabinet_mark.html`, `_phone_background.html`)."""
    mark = config.cabinet_mark
    slug = staff.tenant_slug
    return {
        "mark": {
            "api": f"{_base(slug)}/api/cabinet-mark",
            "icon_url": (
                _file_url(slug, mark.icons.small) if mark.icons else _static_url("icon-192.png")
            ),
            "has_sign": mark.icons is not None,
            "app_name": mark.app_name or "",
            "app_name_max": APP_NAME_MAX_LENGTH,
            "app_name_default": _GENERAL_APP_NAME,
            "backgrounds": [
                {"key": key, "title": title, "checked": key == mark.background}
                for key, title in BACKGROUND_TITLES.items()
            ],
        },
        "phone_background": {
            "api": f"{_base(slug)}/api/cabinet-mark/phone-background",
            "options": [
                {"key": key, "title": title, "checked": key == config.cabinet_phone_background}
                for key, title in PHONE_BACKGROUND_TITLES.items()
            ],
        },
    }


async def set_sign(
    staff: StaffContext, config: TenantConfig, data: bytes, original_name: str
) -> None:
    """«Загрузить» / «Заменить»: негодный файл — ERR-FILES-001…003 текстом узла."""
    before = config.cabinet_mark
    meta = await store_upload(
        FilePurpose.CABINET_MARK, data, original_name, uploaded_by_user_id=staff.user_id
    )
    await _apply(
        staff, before, sign_file_id=meta.id, background=before.background, app_name=before.app_name
    )


async def save_settings(
    staff: StaffContext,
    config: TenantConfig,
    background: CabinetMarkBackground,
    app_name: str | None,
) -> None:
    """«Сохранить»: фон и подпись; другой фон — иконки собираются заново из того же знака."""
    before = config.cabinet_mark
    if (background, app_name) == (before.background, before.app_name):
        return
    await _apply(
        staff,
        before,
        sign_file_id=before.sign_file_id,
        background=background,
        app_name=app_name,
    )


async def remove_sign(staff: StaffContext, config: TenantConfig) -> None:
    """«Убрать»: снова буква и общая иконка; фон и подпись остаются. Знака нет — без изменений."""
    before = config.cabinet_mark
    if before.sign_file_id is None:
        return
    await _apply(
        staff, before, sign_file_id=None, background=before.background, app_name=before.app_name
    )


async def save_phone_background(staff: StaffContext, background: CabinetPhoneBackground) -> None:
    """«Фон кабинета на телефоне» (§8): тот же фон — без изменений и без строки журнала."""
    changed = False

    def mutate(config: TenantConfig) -> TenantConfig:
        nonlocal changed
        changed = config.cabinet_phone_background != background
        return config.model_copy(update={"cabinet_phone_background": background})

    with tenant_context(staff.tenant_id):
        async with session_scope() as session:
            await mutate_tenant_config(session, staff.tenant_id, mutate)
            if not changed:
                return
            record_staff_action(
                session,
                staff.actor(),
                StaffActionRecord(action=StaffAction.CABINET_PHONE_BACKGROUND_CHANGED),
            )
    logger.info(
        "staff.cabinet_phone_background_changed",
        background=background,
        user_id=str(staff.user_id),
    )


async def _apply(
    staff: StaffContext,
    before: CabinetMark,
    *,
    sign_file_id: uuid.UUID | None,
    background: CabinetMarkBackground,
    app_name: str | None,
) -> None:
    """Собрать иконки, поставить знак и удалить прежние файлы. Упало до коммита —
    удаляются новые: прежний знак стоит целиком."""
    new_files: list[uuid.UUID] = []
    if sign_file_id is not None and sign_file_id != before.sign_file_id:
        new_files.append(sign_file_id)
    try:
        icons = before.icons if sign_file_id is not None else None
        if sign_file_id is not None and (new_files or background != before.background):
            stored = await store_icons(
                sign_file_id, BACKGROUND_COLORS[background], uploaded_by_user_id=staff.user_id
            )
            new_files.extend(stored.values())
            icons = CabinetIcons.model_validate(stored)
        after = CabinetMark(
            sign_file_id=sign_file_id, icons=icons, background=background, app_name=app_name
        )
        await _swap(staff, before, after)
    except BaseException:
        await _delete_quietly(new_files)
        raise
    await _delete_quietly([file_id for file_id in before.file_ids if file_id not in after.file_ids])
    logger.info(
        "staff.cabinet_mark_changed",
        has_sign=after.icons is not None,
        background=after.background,
        has_app_name=after.app_name is not None,
        user_id=str(staff.user_id),
    )


async def _swap(staff: StaffContext, before: CabinetMark, after: CabinetMark) -> None:
    """Поставить знак под блокировкой; строка журнала — той же транзакцией. Пока собирались
    иконки, знак сменил другой менеджер — 409: иначе остались бы файлы без ссылки."""

    def mutate(config: TenantConfig) -> TenantConfig:
        if config.cabinet_mark != before:
            raise AppError(
                code=VALIDATION_ERROR_CODE,
                message="The cabinet mark was changed meanwhile",
                status_code=409,
            )
        return config.model_copy(update={"cabinet_mark": after})

    with tenant_context(staff.tenant_id):
        async with session_scope() as session:
            await mutate_tenant_config(session, staff.tenant_id, mutate)
            record_staff_action(
                session, staff.actor(), StaffActionRecord(action=StaffAction.CABINET_MARK_CHANGED)
            )


async def _delete_quietly(file_ids: list[uuid.UUID]) -> None:
    """Удалить файлы узла; не удалился — WARNING (место на томе), а не отказ менеджеру."""
    for file_id in file_ids:
        try:
            await delete_file(file_id)
        except Exception:
            logger.warning("cabinet_mark_cleanup_failed", file_id=str(file_id), exc_info=True)


def _base(tenant_slug: str) -> str:
    return f"/staff/{quote(tenant_slug, safe='')}"


def _file_url(tenant_slug: str, file_id: uuid.UUID) -> str:
    return f"{_base(tenant_slug)}/mark/{file_id}"


def _static_url(filename: str) -> str:
    return f"/staff/static/{filename}?v={STATIC_ASSETS[filename].version}"


def _manifest_icon(url: str, side: int, purpose: str) -> dict[str, str]:
    return {"src": url, "sizes": f"{side}x{side}", "type": "image/png", "purpose": purpose}
