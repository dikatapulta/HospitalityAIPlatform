"""Действие «Перевод проверен» и «Снять отметку» вида «Перевод» (spec 0116 §4; #1619).

Канон `mentor_assign_api.py`: CSRF-щит `browser.require_json_same_origin`, личность —
`mentor.manager_role` (только менеджер, docs/RBAC.md), раздел или казахский язык выключены
у отеля — 404. Тело несёт отпечаток пары со страницы: кодекс сменился, пока она была
открыта, — 409 ERR-MENTOR-010 (`modules/mentor/translations.py`). Дата на листе — не позже
сегодняшней по часам отеля. Скрипт страницы — `static/mentor_translation.js`.
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.mentor import api as mentor_api
from hospitality.shared.db import utc_now
from hospitality.staff_portal import mentor, mentor_translation
from hospitality.staff_portal.browser import require_json_same_origin

router = APIRouter(prefix="/{tenant_slug}/api/mentor/translation", tags=["staff-portal"])


class TranslationBody(BaseModel):
    """`checked: true` — отметить по листу (дата и должность обязательны), `false` — снять."""

    model_config = ConfigDict(extra="forbid")

    article_number: str = Field(pattern=r"^\d{1,6}(-\d{1,6})?$", max_length=16)
    pair_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    checked: bool
    checked_on: date | None = None
    checker_title: str | None = Field(default=None, max_length=mentor_api.CHECKER_TITLE_MAX_CHARS)


class TranslationView(BaseModel):
    checked: bool


@router.post("")
async def mark_translation(request: Request, body: TranslationBody) -> TranslationView:
    """Отметить или снять. Нет даты или должности — 422; дата позже сегодняшней — 422."""
    require_json_same_origin(request)
    staff = await mentor.manager_role(request)
    config = await mentor.require_section(staff)
    if not mentor_translation.kazakh_on(config):
        raise HTTPException(status_code=404)
    if not body.checked:
        await mentor_api.unmark_translation(body.pair_digest)
        return TranslationView(checked=False)
    title = (body.checker_title or "").strip()
    if body.checked_on is None or not title:
        raise HTTPException(status_code=422, detail="checked_on и checker_title обязательны")
    if body.checked_on > utc_now().astimezone(config.tzinfo).date():
        raise HTTPException(status_code=422, detail="checked_on позже сегодняшней даты отеля")
    await mentor_api.mark_translation_checked(
        body.article_number,
        digest=body.pair_digest,
        checked_on=body.checked_on,
        checker_title=title,
        marked_by_user_id=staff.user_id,
    )
    return TranslationView(checked=True)
