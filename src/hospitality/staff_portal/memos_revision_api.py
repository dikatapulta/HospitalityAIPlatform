"""Доработка записки (spec 0095 §5, §8; PR 4б серии #1397, #1957): новая редакция под
подтверждением, поручение цепочкой, «Пропустить», «Забрать доработку», примечания. Кроме «Возврата
депозита» — только у отеля с флагом `memo_revisions_enabled` (§5.2): решает модуль.

Канон `memos_ack_api.py`: CSRF-щит `browser.require_json_same_origin`, личность —
`staff_auth.require_role` любого уровня, раздел выключен у отеля — 404. Кто вправе и в каком
статусе — модуль `memos` (`revising`, `revision_tasks`: ERR-MEMO-001 чужому, -002 не по статусу
или не в свою очередь, ERR-PLATFORM-002 `unchanged`, `self_assigned`, `not_a_member`,
`unknown_template`).
- `POST …/{id}/revision/begin`, `…/complete` — «Сохранить редакцию», «Готово — передать
  дальше», «Сдать доработку»: окно подтверждения (`memo_confirm.js` с `{id}/revision`),
  действие `memo_revise`, без образца подписи. Текст закупки правит только её форма
  (`keep_purchase_text`, spec 0093 §4).
- `POST …/{id}/revision/assign`, `…/skip`, `…/recall`, `…/note` — без подтверждения, как
  вопрос: не подпись.
Пуши (§8) — после ответа (`BackgroundTasks`): сбой службы пуша шаг не отменяет. Номер записки
в пуше, без заголовка (spec 0077 §9). В логах — только id (пишет модуль).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import BaseModel, ConfigDict

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import budgets_purchase_memo, memos, memos_push
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.memos import card_href
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer, module_answer

router = APIRouter(prefix="/{tenant_slug}/api/memos", tags=["staff-portal"])


class ReviseIntent(memos_api.RevisionDraft):
    """Новая редакция: текст, поля и номер открытой редакции (§5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["revise"] = "revise"


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: ReviseIntent


class CompleteBody(ConfirmAnswer):
    intent: ReviseIntent


async def _actor(request: Request) -> StaffContext:
    """CSRF и личность — до всего; затем раздел у отеля: выключен — 404."""
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    await memos.require_section(staff)
    return staff


async def _push(
    background: BackgroundTasks,
    staff: StaffContext,
    memo_id: uuid.UUID,
    *pushes: tuple[Collection[uuid.UUID | None], str],
) -> None:
    """Пуши с номером записки: каждому списку — свой текст; никого — ничего."""
    targets = [
        ([user_id for user_id in user_ids if user_id is not None], text)
        for user_ids, text in pushes
    ]
    if not any(user_ids for user_ids, _ in targets):
        return
    number = (await memos_api.memo_participants(staff, memo_id)).number
    for user_ids, text in targets:
        if user_ids:
            background.add_task(
                memos_push.notify,
                staff.tenant_id,
                memo_id,
                user_ids,
                text.format(number=number),
                url=card_href(staff, memo_id),
            )


@router.post("/{memo_id:uuid}/revision/begin", summary="Новая редакция: окно подтверждения")
async def begin(request: Request, memo_id: uuid.UUID, body: BeginBody) -> dict[str, str | None]:
    staff = await _actor(request)
    started = await memos_api.begin_revision(
        staff, memo_id, body.intent, on_text=budgets_purchase_memo.keep_purchase_text
    )
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/{memo_id:uuid}/revision/complete", summary="Новая редакция: ключ или пароль")
async def complete(
    request: Request, memo_id: uuid.UUID, body: CompleteBody, background: BackgroundTasks
) -> dict[str, str]:
    """Редакция k + 1; на доработке — очередь следующему или сдача поручившему (§5)."""
    staff = await _actor(request)
    saved = await memos_api.complete_revision(
        staff,
        memo_id,
        body.intent,
        module_answer(request, body),
        on_text=budgets_purchase_memo.keep_purchase_text,
    )
    await _push(
        background,
        staff,
        memo_id,
        ([saved.handed_to_id], rtexts.PUSH_ASSIGNED),
        ([saved.submitted_to_id], rtexts.PUSH_SUBMITTED),
        (saved.signed_before_ids, rtexts.PUSH_CHANGED),
        (saved.approver_ids, rtexts.PUSH_APPROVE),
    )
    return {"status": "revised", "revision": str(saved.number)}


@router.post("/{memo_id:uuid}/revision/assign", summary="«Поручить доработку» цепочкой")
async def assign(
    request: Request,
    memo_id: uuid.UUID,
    body: memos_api.RevisionAssignment,
    background: BackgroundTasks,
) -> dict[str, bool]:
    staff = await _actor(request)
    first = await memos_api.assign_revision(staff, memo_id, body)
    await _push(background, staff, memo_id, ([first], rtexts.PUSH_ASSIGNED))
    return {"ok": True}


@router.post("/{memo_id:uuid}/revision/skip", summary="«Пропустить» того, чья очередь")
async def skip(
    request: Request, memo_id: uuid.UUID, background: BackgroundTasks
) -> dict[str, bool]:
    """Следующему — «Вам поручена доработка»; пропущен последний — записка снова на подписи."""
    staff = await _actor(request)
    following = await memos_api.skip_revision(staff, memo_id)
    await _push(background, staff, memo_id, ([following], rtexts.PUSH_ASSIGNED))
    return {"ok": True}


@router.post("/{memo_id:uuid}/revision/recall", summary="«Забрать доработку»")
async def recall(
    request: Request, memo_id: uuid.UUID, background: BackgroundTasks
) -> dict[str, bool]:
    staff = await _actor(request)
    turn = await memos_api.recall_revision(staff, memo_id)
    await _push(background, staff, memo_id, ([turn], rtexts.PUSH_RECALLED))
    return {"ok": True}


@router.post("/{memo_id:uuid}/revision/note", summary="Примечание к доработке")
async def note(
    request: Request,
    memo_id: uuid.UUID,
    body: memos_api.RevisionNoteInput,
    background: BackgroundTasks,
) -> dict[str, bool]:
    staff = await _actor(request)
    party = await memos_api.add_revision_note(staff, memo_id, body)
    await _push(background, staff, memo_id, (party, rtexts.PUSH_NOTE))
    return {"ok": True}
