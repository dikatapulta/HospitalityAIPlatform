"""Действия закупки в «Бюджетах» (spec 0093 §4, §8): черновик, строка под суммой, «Закупка
завершена».

Канон `budgets_api.py`: CSRF-щит, любой уровень, флаг отеля (`budgets.section_action`); права
на подразделение проверяет модуль — ERR-BUDGET-001. Черновик записки и закупка пишутся одной
транзакцией (`budgets_purchase_form.save`). Отправку, подпись и отзыв ведут действия записки
(`memos_actions_api`): подтверждение у них одно на все записки, а закупка идёт следом в той же
транзакции (`budgets_purchase_memo.follow_step`).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Request

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import budgets, budgets_purchase_form
from hospitality.staff_portal.budgets_purchase_form import PreviewBody, PurchaseBody
from hospitality.staff_portal.budgets_purchase_memo import form_path
from hospitality.staff_portal.memos import card_href

router = APIRouter(prefix="/{tenant_slug}/api/budgets/purchases", tags=["staff-portal"])


async def _actor(request: Request) -> tuple[StaffContext, TenantConfig]:
    staff = await budgets.section_action(request)
    return staff, await budgets.require_view(staff)


def _saved(staff: StaffContext, memo_id: uuid.UUID) -> dict[str, str]:
    return {
        "id": str(memo_id),
        "href": card_href(staff, memo_id),
        "edit_href": f"{form_path(staff)}/{memo_id}/edit",
    }


@router.post("", summary="Бюджеты: черновик закупки и её записки (spec 0093 §4)")
async def create_purchase_draft(request: Request, body: PurchaseBody) -> dict[str, str]:
    staff, config = await _actor(request)
    return _saved(staff, await budgets_purchase_form.save(staff, config, body, None))


@router.post("/preview", summary="Бюджеты: «Свободно сейчас … → после этой закупки …»")
async def preview_purchase(request: Request, body: PreviewBody) -> dict[str, Any]:
    staff, config = await _actor(request)
    return await budgets_purchase_form.preview(staff, config, body)


@router.post("/{memo_id:uuid}", summary="Бюджеты: сохранить свой черновик закупки")
async def update_purchase_draft(
    request: Request, memo_id: uuid.UUID, body: PurchaseBody
) -> dict[str, str]:
    staff, config = await _actor(request)
    return _saved(staff, await budgets_purchase_form.save(staff, config, body, memo_id))


@router.post(
    "/{purchase_id:uuid}/complete",
    summary="Бюджеты: «Закупка завершена» — остаток обязательства свободен (spec 0093 §4)",
)
async def complete_purchase(request: Request, purchase_id: uuid.UUID) -> dict[str, bool]:
    staff, _ = await _actor(request)
    await budgets_api.complete_purchase(staff, purchase_id)
    return {"ok": True}
