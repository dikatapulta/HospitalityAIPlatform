"""«Скачать архив» хранителя (spec 0088 §3): окно подтверждения и файл месяца.

Канон `memos_demands_api.py`: CSRF-щит JSON, личность любого уровня, раздел у отеля; кто
хранитель — решает модуль по базе на каждом шаге (иначе ERR-AUTH-003). `begin` отдаёт
вызов подтверждения, `complete` принимает ключ или пароль и отвечает самим файлом:
`no-store`, вложением, SHA-256 — заголовком `X-Archive-Sha256` (страница показывает её
хранителю). Файла на сервере не остаётся. В логах — только id, месяц и число (модуль).
Скачал суперадмин, хранитель по умолчанию (#1358), — после ответа пуш менеджерам отеля.
"""

from __future__ import annotations

import functools
from datetime import date
from typing import Annotated, Final, Literal

from fastapi import APIRouter, BackgroundTasks, Path, Request, Response
from pydantic import BaseModel, ConfigDict

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.files import attachment_disposition
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos, memos_archive_file, memos_push
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer, module_answer

router = APIRouter(prefix="/{tenant_slug}/api/memos/archive", tags=["staff-portal"])

ARCHIVE_FILE_NAME: Final = "архив-записок-{month}.zip"
# «2026-11»: месяц адреса; закончился ли он и есть ли записки — решает модуль.
_Month = Annotated[str, Path(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")]


class ArchiveIntent(BaseModel):
    """«Скачать архив» — единственное действие под именем у архива."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["archive"] = "archive"


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: ArchiveIntent


class CompleteBody(ConfirmAnswer):
    intent: ArchiveIntent


async def _actor(request: Request) -> tuple[StaffContext, TenantConfig]:
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    return staff, await memos.require_section(staff)


def _first_day(month: str) -> date:
    return date.fromisoformat(f"{month}-01")


@router.post("/{month}/begin", summary="Архив записок: окно подтверждения")
async def begin(request: Request, month: _Month, body: BeginBody) -> dict[str, str | None]:
    del body  # действие одно — «Скачать архив»
    staff, _ = await _actor(request)
    started = await memos_api.begin_archive(staff, _first_day(month))
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/{month}/complete", summary="Архив записок: ответ ключа или пароль → файл")
async def complete(
    request: Request, month: _Month, body: CompleteBody, background: BackgroundTasks
) -> Response:
    staff, config = await _actor(request)
    file = await memos_api.complete_archive(
        staff,
        _first_day(month),
        module_answer(request, body),
        functools.partial(memos_archive_file.build, staff, config),
    )
    if file.by_superadmin:
        background.add_task(
            memos_push.notify_superadmin_export, staff, _first_day(month), file.export_id
        )
    return Response(
        content=file.content,
        media_type="application/zip",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": attachment_disposition(ARCHIVE_FILE_NAME.format(month=month)),
            "X-Archive-Sha256": file.sha256,
        },
    )
