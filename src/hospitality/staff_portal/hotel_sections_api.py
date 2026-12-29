"""Действия экрана «Разделы отеля» (spec 0087 §6, #1215): сохранить набор; блок
«ИИ-помощники» (spec 0094 §2) — переключатели «Помощник», «Оформить» и «Ответы на отзывы»
(spec 0111 §4).

Канон `queue_api.py`: CSRF-щит (`browser.require_json_same_origin`), личность —
`staff_superadmin.require_superadmin` (spec 0044), исходы — конверт ошибок R-8. Запись,
отказ `ERR-PLATFORM-013` и событие «кто, было, стало» — `cabinet_sections.store_sections`,
те же, что у команды оператора. Переключатели — `staff_help.store_ai_helpers`, событие
`ai_helpers_updated` «кто, было, стало». Действия зовёт `static/hotel_sections.js`.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.platform import cabinet_sections, staff_superadmin
from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.staff_portal import staff_help
from hospitality.staff_portal.browser import require_json_same_origin

router = APIRouter(prefix="/{tenant_slug}/api/sections", tags=["staff-portal"])


class SectionsBody(BaseModel):
    """Набор ЦЕЛИКОМ; `null` — снова все разделы. Поле обязательно: пустое тело набор не
    снимает. Незнакомый ключ — 422 схемы."""

    model_config = ConfigDict(extra="forbid")

    sections: tuple[CabinetSection, ...] | None = Field(max_length=len(CabinetSection))


@router.post("", summary="Разделы отеля: сохранить набор")
async def save_sections(request: Request, body: SectionsBody) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await staff_superadmin.require_superadmin(request)
    await cabinet_sections.store_sections(
        staff.tenant_id, body.sections, actor_user_id=staff.user_id
    )
    return {"ok": True}


class AiHelpersBody(BaseModel):
    """Все переключатели ЦЕЛИКОМ: пустое тело ничего не выключает."""

    model_config = ConfigDict(extra="forbid")

    staff_help: bool
    memo_format: bool
    reviews: bool


@router.post("/ai", summary="Разделы отеля: переключатели «ИИ-помощники» (spec 0094 §2)")
async def save_ai_helpers(request: Request, body: AiHelpersBody) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await staff_superadmin.require_superadmin(request)
    await staff_help.store_ai_helpers(
        staff.tenant_id,
        staff_help=body.staff_help,
        memo_format=body.memo_format,
        reviews=body.reviews,
        actor_user_id=staff.user_id,
    )
    return {"ok": True}
