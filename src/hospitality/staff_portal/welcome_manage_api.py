"""Действия менеджера и старшего Welcome-тренинга (spec 0118 §13; #1886).

Канон `mentor_assign_api.py`: CSRF-щит, личность, раздел у отеля (выключен — 404) — до всего;
загрузки — канон `memos_logo_api.py`: право раньше чтения тела, тело читает только
`platform/upload_form.read_upload_form`. Подтвердить дело вправе менеджер и старший службы новичка
(docs/RBAC.md), остальное — менеджер. Кого касается действие, сверяет `welcome_manage`: чужая
учётка — 404. Скрипты — `static/welcome_manage.js`, у перевода — `static/mentor_translation.js`.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Final

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.file_archive import ARCHIVE_MAX_BYTES
from hospitality.platform.file_content import max_upload_bytes
from hospitality.platform.files import ERR_FILE_TOO_LARGE, FilePurpose
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.upload_form import (
    UploadBodyTooLargeError,
    UploadForm,
    UploadFormError,
    read_upload_form,
)
from hospitality.shared.db import utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.staff_portal import pages, welcome, welcome_manage
from hospitality.staff_portal.browser import require_json_same_origin, require_upload_same_origin

router = APIRouter(prefix="/{tenant_slug}/api/welcome/manage", tags=["staff-portal"])

# Запас на разметку multipart и текстовые поля.
_FORM_BYTES: Final = 64 * 1024
_COURSE_BODY_BYTES: Final = ARCHIVE_MAX_BYTES + _FORM_BYTES
_PHOTO_BODY_BYTES: Final = max_upload_bytes(FilePurpose.WELCOME_PHOTO) + _FORM_BYTES
_MEGABYTE: Final = 1024 * 1024
# Сотрудников у отеля — сотни; предел — с запасом.
MAX_ASSIGN: Final = 1000


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssignBody(_Body):
    """`tracks: null` — дорожки не менять, пустой список — только общие шаги."""

    user_ids: list[uuid.UUID] = Field(min_length=1, max_length=MAX_ASSIGN)
    assigned: bool
    tracks: list[Annotated[str, StringConstraints(max_length=150)]] | None = Field(
        default=None, max_length=20
    )


class SinceBody(_Body):
    since: date | None


class ConfirmBody(_Body):
    confirmed: bool


class TranslationBody(_Body):
    """`checked: true` — отметить по листу (дата и должность обязательны), `false` — снять."""

    unit: str = Field(min_length=1, max_length=40)
    pair_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    checked: bool
    checked_on: date | None = None
    checker_title: str | None = Field(default=None, max_length=mentor_api.CHECKER_TITLE_MAX_CHARS)


async def _manager(request: Request) -> tuple[StaffContext, TenantConfig]:
    require_json_same_origin(request)
    staff = await pages.manager_role(request)
    return staff, await welcome.require_section(staff)


async def _uploading_manager(request: Request) -> StaffContext:
    require_upload_same_origin(request)
    staff = await pages.manager_role(request)
    await welcome.require_section(staff)
    return staff


@router.post("/assign")
async def assign(request: Request, body: AssignBody) -> dict[str, bool]:
    """Назначить курс, снять или поправить дорожки. Кто-то не из этого отеля — 404 ERR-AUTH-008,
    дорожки такой нет — 409 ERR-MENTOR-013: ничего не записано."""
    staff, _ = await _manager(request)
    learners = await welcome_manage.require_learners(staff, body.user_ids)
    await mentor_api.assign_welcome(
        sorted(learner.user_id for learner in learners),
        assigned=body.assigned,
        tracks=body.tracks,
        actor_user_id=staff.user_id,
    )
    return {"ok": True}


@router.post("/since")
async def newcomers_since(request: Request, body: SinceBody) -> dict[str, bool]:
    """«Показывать новым с …» — начало дня по часам отеля; `null` — только назначенным."""
    _, config = await _manager(request)
    await mentor_api.set_welcome_newcomers_since(
        welcome_manage.since_moment(body.since, config.tzinfo)
    )
    return {"ok": True}


@router.post("/tasks/{user_id}/{task_key}")
async def confirm_task(
    request: Request, user_id: uuid.UUID, task_key: str, body: ConfirmBody
) -> ConfirmBody:
    """Подтвердить дело новичка или снять подтверждение. Старшему чужая служба — 404; своё дело
    и ещё не отмеченное — 409 ERR-MENTOR-013."""
    require_json_same_origin(request)
    staff = await pages.senior_role(request)
    await welcome.require_section(staff)
    learner = await welcome_manage.require_learner(staff, user_id)
    await mentor_api.confirm_welcome_task(
        learner, task_key, confirmed=body.confirmed, actor_user_id=staff.user_id
    )
    return body


@router.post("/course")
async def upload_course(request: Request) -> mentor_api.WelcomeUpload:
    """Заменить курс архивом. Ошибка разметки — 422 ERR-MENTOR-011 с файлом и строкой, прежний
    курс работает; курс уже заменил другой менеджер — 409 ERR-MENTOR-014."""
    staff = await _uploading_manager(request)
    form = await _read_form(request, _COURSE_BODY_BYTES, ARCHIVE_MAX_BYTES)
    if not form.files:
        raise _invalid("Course archive is expected")
    services = {category.key: category.name for category in await requests_api.list_categories()}
    return await mentor_api.replace_welcome_course(
        form.files[0].data, service_names=services, uploaded_by_user_id=staff.user_id
    )


@router.post("/people/{person_id}")
async def edit_person(request: Request, person_id: uuid.UUID) -> mentor_api.WelcomePerson:
    """Имя и, если прислано, фото на карточке «Люди». Новое имя без фото — прежнее фото уходит."""
    staff = await _uploading_manager(request)
    form = await _read_form(request, _PHOTO_BODY_BYTES, max_upload_bytes(FilePurpose.WELCOME_PHOTO))
    try:
        edit = mentor_api.WelcomePersonEdit(
            full_name=form.fields.get("full_name", ""),
            drop_photo=form.fields.get("drop_photo") == "1",
        )
    except ValidationError:
        raise _invalid("Name is empty or too long") from None
    return await mentor_api.edit_welcome_person(
        person_id,
        edit,
        photo=form.files[0].data if form.files else None,
        edited_by_user_id=staff.user_id,
    )


@router.post("/people/{person_id}/clear")
async def clear_person(request: Request, person_id: uuid.UUID) -> dict[str, bool]:
    """Убрать имя и фото; должность и «с чем обращаться» остаются."""
    staff, _ = await _manager(request)
    await mentor_api.clear_welcome_person(person_id, edited_by_user_id=staff.user_id)
    return {"ok": True}


@router.post("/translation")
async def mark_translation(request: Request, body: TranslationBody) -> dict[str, bool]:
    """«Перевод проверен» по листу или «Снять отметку» — как у статьи кодекса
    (`mentor_translation_api.py`); текст сменился — 409 ERR-MENTOR-010."""
    staff, config = await _manager(request)
    if not body.checked:
        await mentor_api.unmark_translation(body.pair_digest)
        return {"checked": False}
    title = (body.checker_title or "").strip()
    if body.checked_on is None or not title:
        raise HTTPException(status_code=422, detail="checked_on и checker_title обязательны")
    if body.checked_on > utc_now().astimezone(config.tzinfo).date():
        raise HTTPException(status_code=422, detail="checked_on позже сегодняшней даты отеля")
    await mentor_api.mark_welcome_translation(
        body.unit,
        digest=body.pair_digest,
        checked_on=body.checked_on,
        checker_title=title,
        marked_by_user_id=staff.user_id,
    )
    return {"checked": True}


async def _read_form(request: Request, max_body_bytes: int, max_file_bytes: int) -> UploadForm:
    try:
        return await read_upload_form(request, max_body_bytes=max_body_bytes, max_files=1)
    except UploadBodyTooLargeError as exc:
        raise AppError(
            code=ERR_FILE_TOO_LARGE,
            message=f"Файл больше {max_file_bytes // _MEGABYTE} МБ. Уменьшите фото и повторите.",
            status_code=413,
        ) from exc
    except UploadFormError as exc:
        raise _invalid("The form could not be read") from exc


def _invalid(message: str) -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=message, status_code=422)
