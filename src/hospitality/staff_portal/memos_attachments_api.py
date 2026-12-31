"""Прикрепить и убрать вложение черновика записки (spec 0077 §5.2, #1369, PR 9в).

Прикрепить — канон `memos_demands_api.py`: CSRF-щит загрузки `browser.require_upload_same_origin`
и личность — до чтения тела, тело — только `platform/upload_form.read_upload_form` (потолок —
10 МБ назначения `memo_attachment` и запас на разметку multipart), один файл в поле `file`.
Кто и в каком статусе прикрепляет, флаг приёма отеля и место — модуль, и до чтения тела
(`check_attach`, sec#62), и ещё раз с файлом (`attach_file`): чужая запись и снятый флаг —
ERR-MEMO-001, не черновик — ERR-MEMO-002, шестой — 422 `too_many_attachments`, потолок
неотправленных — 422 `unsent_attachments_full`; файл — узел файлов (ERR-FILES-001…003, 007,
текст для экрана — в `message`). Ответ — строка черновика (`memos_attachments.file_row`).

Убрать — JSON по CSRF-контракту, право — модуль (`remove_attachment`). В логах — только id.
"""

from __future__ import annotations

import uuid
from typing import Final

from fastapi import APIRouter, Request

from hospitality.modules.memos import api as memos_api
from hospitality.platform.file_content import RejectReason, max_upload_bytes
from hospitality.platform.file_rejections import rejection_error
from hospitality.platform.files import FilePurpose
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.upload_form import (
    UploadBodyTooLargeError,
    UploadedPart,
    UploadFormError,
    read_upload_form,
)
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.staff_portal import memos, memos_attachments
from hospitality.staff_portal.browser import require_json_same_origin, require_upload_same_origin

router = APIRouter(
    prefix="/{tenant_slug}/api/memos/{memo_id:uuid}/attachments", tags=["staff-portal"]
)

# Тело загрузки: потолок вложения (10 МБ) и запас на разметку multipart.
_ATTACHMENT_BODY_BYTES: Final = max_upload_bytes(FilePurpose.MEMO_ATTACHMENT) + 64 * 1024


async def read_file_part(request: Request) -> UploadedPart:
    """Единственный файл загрузки — и у черновика, и у новой редакции (`memos_revision_api`)."""
    try:
        form = await read_upload_form(request, max_body_bytes=_ATTACHMENT_BODY_BYTES, max_files=1)
    except UploadBodyTooLargeError as exc:
        raise rejection_error(FilePurpose.MEMO_ATTACHMENT, RejectReason.TOO_LARGE) from exc
    except UploadFormError as exc:
        raise AppError(
            code=VALIDATION_ERROR_CODE, message="The form could not be read", status_code=422
        ) from exc
    if len(form.files) != 1:
        raise AppError(
            code=VALIDATION_ERROR_CODE, message="Exactly one file is expected", status_code=422
        )
    return form.files[0]


@router.post("", summary="Прикрепить файл к своему черновику записки")
async def attach(request: Request, memo_id: uuid.UUID) -> dict[str, str]:
    require_upload_same_origin(request)
    staff = await memos.any_role(request)
    await memos.require_section(staff)
    await memos_api.check_attach(staff, memo_id)
    part = await read_file_part(request)
    attached = await memos_api.attach_file(staff, memo_id, part.data, part.filename)
    return memos_attachments.file_row(staff, memo_id, attached)


async def _actor(request: Request) -> StaffContext:
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    await memos.require_section(staff)
    return staff


@router.post("/{attachment_id:uuid}/remove", summary="Убрать вложение из своего черновика")
async def remove(request: Request, memo_id: uuid.UUID, attachment_id: uuid.UUID) -> dict[str, bool]:
    staff = await _actor(request)
    await memos_api.remove_attachment(staff, memo_id, attachment_id)
    return {"ok": True}
