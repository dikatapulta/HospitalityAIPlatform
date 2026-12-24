"""Знак отеля в кабинете: манифест и картинки до входа, действия менеджера (spec 0115 §4–§5, §8).

Манифест и картинки — без сессии, как знак гостевого чата (`channels/web/router.hotel_logo`):
страница входа показывает их до пароля, а манифест браузер запрашивает без cookie. Это не
данные людей. Действия — канон `memos_logo_api.py`: CSRF-щит, право менеджера до чтения тела,
тело загрузки читает только `platform/upload_form.read_upload_form`; их зовёт
`static/cabinet_mark.js`.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Final

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from hospitality.platform import staff_auth
from hospitality.platform.cabinet_mark import (
    APP_NAME_MAX_LENGTH,
    CabinetMarkBackground,
    CabinetPhoneBackground,
)
from hospitality.platform.config import (
    TENANT_NOT_CONFIGURED_ERROR_CODE,
    TenantConfig,
)
from hospitality.platform.file_content import max_upload_bytes
from hospitality.platform.files import ERR_FILE_TOO_LARGE, FilePurpose, file_response
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.upload_form import (
    UploadBodyTooLargeError,
    UploadedPart,
    UploadFormError,
    read_upload_form,
)
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.static_cache import IMMUTABLE, versioned_cache_control
from hospitality.staff_portal import cabinet_mark, queue
from hospitality.staff_portal.browser import require_json_same_origin, require_upload_same_origin

router = APIRouter(prefix="/{tenant_slug}", tags=["staff-portal"])

_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)
# Тело загрузки: потолок картинки узла (5 МБ) и запас на разметку multipart.
_SIGN_BODY_BYTES: Final = max_upload_bytes(FilePurpose.CABINET_MARK) + 64 * 1024


class SettingsBody(BaseModel):
    """«Сохранить»: фон иконки и подпись под ней; пустая подпись — общая «Кабинет»."""

    model_config = ConfigDict(extra="forbid")

    background: CabinetMarkBackground
    # Управляющие знаки и переводы строк в подписи не нужны никому.
    app_name: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, max_length=APP_NAME_MAX_LENGTH, pattern=r"^[^\x00-\x1f\x7f]*$"
        ),
    ]


class PhoneBackgroundBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    background: CabinetPhoneBackground


@router.get("/manifest.webmanifest", include_in_schema=False)
async def hotel_manifest(tenant_slug: str, v: str | None = None) -> Response:
    """Манифест приложения отеля; кэш навсегда — только адресу с нынешней версией (#1709)."""
    hotel, mark = await cabinet_mark.hotel_mark(tenant_slug)
    version = cabinet_mark.manifest_version(hotel.slug, mark)
    return Response(
        json.dumps(cabinet_mark.manifest(hotel.slug, mark), ensure_ascii=False),
        media_type="application/manifest+json",
        headers={"Cache-Control": versioned_cache_control(v, version)},
    )


@router.get("/mark/{file_id:uuid}", include_in_schema=False)
async def mark_file(tenant_slug: str, file_id: uuid.UUID) -> Response:
    """Знак или иконка из тех, что стоят сейчас; новая картинка — новый id, поэтому кэш — год."""
    response = file_response(await cabinet_mark.read_mark_file(tenant_slug, file_id))
    response.headers["Cache-Control"] = IMMUTABLE
    return response


@router.post("/api/cabinet-mark/sign", summary="Знак отеля в кабинете: загрузить или заменить")
async def set_sign(request: Request) -> dict[str, bool]:
    """Один файл в поле `sign`; проверку, перекодировку и отказы 001–003 даёт узел файлов."""
    require_upload_same_origin(request)
    staff = await _manager_role(request)
    config = await _config(staff)
    part = await _read_sign_form(request)
    await cabinet_mark.set_sign(staff, config, part.data, part.filename)
    return {"ok": True}


@router.post("/api/cabinet-mark/remove", summary="Знак отеля в кабинете: убрать")
async def remove_sign(request: Request) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await _manager_role(request)
    await cabinet_mark.remove_sign(staff, await _config(staff))
    return {"ok": True}


@router.post("/api/cabinet-mark", summary="Иконка кабинета: фон и подпись")
async def save_settings(request: Request, body: SettingsBody) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await _manager_role(request)
    await cabinet_mark.save_settings(
        staff, await _config(staff), body.background, body.app_name or None
    )
    return {"ok": True}


@router.post("/api/cabinet-mark/phone-background", summary="Фон кабинета на телефоне")
async def save_phone_background(request: Request, body: PhoneBackgroundBody) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await _manager_role(request)
    await cabinet_mark.save_phone_background(staff, body.background)
    return {"ok": True}


async def _config(staff: StaffContext) -> TenantConfig:
    config = await queue.hotel_config(staff.tenant_id)
    if config is None:
        raise AppError(
            code=TENANT_NOT_CONFIGURED_ERROR_CODE,
            message="Tenant is not configured",
            status_code=409,
        )
    return config


async def _read_sign_form(request: Request) -> UploadedPart:
    try:
        form = await read_upload_form(request, max_body_bytes=_SIGN_BODY_BYTES, max_files=1)
    except UploadBodyTooLargeError as exc:
        raise AppError(
            code=ERR_FILE_TOO_LARGE, message="Картинка больше 5 МБ.", status_code=413
        ) from exc
    except UploadFormError as exc:
        raise AppError(
            code=VALIDATION_ERROR_CODE, message="The form could not be read", status_code=422
        ) from exc
    if len(form.files) != 1:
        raise AppError(
            code=VALIDATION_ERROR_CODE, message="Exactly one picture is expected", status_code=422
        )
    return form.files[0]
