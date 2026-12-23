"""«Скачать архив» хранителя (spec 0088 §3): окно подтверждения и файл месяца.

Канон `memos_demands_api.py`: CSRF-щит JSON, личность любого уровня, раздел у отеля; кто
хранитель — решает модуль по базе на каждом шаге (иначе ERR-AUTH-003). `begin` отдаёт
вызов подтверждения, `complete` принимает ключ или пароль и отвечает самим файлом:
`no-store`, вложением, SHA-256 — заголовком `X-Archive-Sha256` (страница показывает её
хранителю). Файла на сервере не остаётся. В логах — только id, месяц и число (модуль).
Скачал суперадмин, хранитель по умолчанию (#1358), — после ответа пуш менеджерам отеля.
Выгрузка за период с отбором (§3.1, #1396) — `selection/begin` и `selection/complete`, тем же
путём; отбор — в намерении.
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
from hospitality.staff_portal import memos, memos_archive_file, memos_push, memos_selection
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer, module_answer

router = APIRouter(prefix="/{tenant_slug}/api/memos/archive", tags=["staff-portal"])

ARCHIVE_FILE_NAME: Final = "архив-записок-{month}.zip"
# «2026-11»: месяц адреса; закончился ли он и есть ли записки — решает модуль. Цифры — `[0-9]`:
# `\d` пропустил бы «20２６-03», и `date.fromisoformat` ответил бы 500 вместо 422.
_Month = Annotated[str, Path(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")]


class ArchiveIntent(BaseModel):
    """«Скачать архив» — единственное действие под именем у архива."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["archive"] = "archive"


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: ArchiveIntent


class CompleteBody(ConfirmAnswer):
    intent: ArchiveIntent


class SelectionIntent(memos_api.ArchiveSelection):
    """«Скачать выгрузку» (§3.1): даты и отбор едут в намерении — их подтверждает пароль
    или ключ, и `complete` собирает ровно подтверждённое."""

    kind: Literal["archive"] = "archive"

    def selection(self) -> memos_api.ArchiveSelection:
        return memos_api.ArchiveSelection.model_validate(self.model_dump(exclude={"kind"}))


class SelectionBeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: SelectionIntent


class SelectionCompleteBody(ConfirmAnswer):
    intent: SelectionIntent


async def _actor(request: Request) -> tuple[StaffContext, TenantConfig]:
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    return staff, await memos.require_section(staff)


def _first_day(month: str) -> date:
    return date.fromisoformat(f"{month}-01")


# Выгрузка — раньше месяца: адрес `selection/begin` иначе разобрал бы маршрут `{month}`.
@router.post("/selection/begin", summary="Выгрузка записок за период: окно подтверждения")
async def begin_selection(request: Request, body: SelectionBeginBody) -> dict[str, str | None]:
    staff, _ = await _actor(request)
    started = await memos_api.begin_selection(staff, body.intent.selection())
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/selection/complete", summary="Выгрузка записок за период: подтверждение → файл")
async def complete_selection(
    request: Request, body: SelectionCompleteBody, background: BackgroundTasks
) -> Response:
    staff, config = await _actor(request)
    selection = body.intent.selection()
    file = await memos_api.complete_selection(
        staff,
        selection,
        module_answer(request, body),
        functools.partial(memos_archive_file.build, staff, config),
    )
    if file.by_superadmin:
        push = memos_selection.PUSH.format(period=memos_selection.period_text(selection))
        background.add_task(memos_push.notify_superadmin_export, staff, push, file.export_id)
    return _file_response(file, memos_selection.file_name(selection))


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
        push = texts.PUSH_SUPERADMIN_ARCHIVE.format(month=texts.month_text(_first_day(month)))
        background.add_task(memos_push.notify_superadmin_export, staff, push, file.export_id)
    return _file_response(file, ARCHIVE_FILE_NAME.format(month=month))


def _file_response(file: memos_api.ArchiveFile, name: str) -> Response:
    return Response(
        content=file.content,
        media_type="application/zip",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": attachment_disposition(name),
            "X-Archive-Sha256": file.sha256,
        },
    )
