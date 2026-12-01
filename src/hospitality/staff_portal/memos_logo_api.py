"""«Логотип для печати»: загрузить, заменить, убрать (spec 0077 §5.1; #1225).

Канон `chat_look_api.py`: CSRF-щит загрузки, право менеджера — до чтения тела; тело читает
только `platform/upload_form.read_upload_form`. Раздел выключен у отеля — 404. Действия
зовёт `static/memo_logo.js`; отдача файла — страница `memos_pages.memo_logo`.
"""

from __future__ import annotations

from typing import Final

from fastapi import APIRouter, Request

from hospitality.platform import staff_auth
from hospitality.platform.file_content import max_upload_bytes
from hospitality.platform.files import ERR_FILE_TOO_LARGE, FilePurpose
from hospitality.platform.models import StaffRole
from hospitality.platform.upload_form import (
    UploadBodyTooLargeError,
    UploadedPart,
    UploadFormError,
    read_upload_form,
)
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.staff_portal import memos, memos_logo
from hospitality.staff_portal.browser import require_json_same_origin, require_upload_same_origin

router = APIRouter(prefix="/{tenant_slug}/api/memos/logo", tags=["staff-portal"])

_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)
# Тело загрузки: потолок картинки узла (5 МБ) и запас на разметку multipart.
_LOGO_BODY_BYTES: Final = max_upload_bytes(FilePurpose.DOCUMENT_LOGO) + 64 * 1024


@router.post("", summary="Логотип для печати записок: загрузить или заменить")
async def set_logo(request: Request) -> dict[str, bool]:
    """Один файл в поле `logo`; проверку, перекодировку и отказы 001–003 даёт узел файлов."""
    require_upload_same_origin(request)
    staff = await _manager_role(request)
    await memos.require_section(staff)
    part = await _read_logo_form(request)
    await memos_logo.set_logo(staff, part.data, part.filename)
    return {"ok": True}


@router.post("/remove", summary="Логотип для печати записок: убрать")
async def remove_logo(request: Request) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await _manager_role(request)
    await memos.require_section(staff)
    await memos_logo.remove_logo(staff)
    return {"ok": True}


async def _read_logo_form(request: Request) -> UploadedPart:
    try:
        form = await read_upload_form(request, max_body_bytes=_LOGO_BODY_BYTES, max_files=1)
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
