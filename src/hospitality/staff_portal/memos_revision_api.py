"""Доработка записки (spec 0095 §5, §5.2, §8; #1397, #1957): новая редакция под подтверждением и её
файлы, поручение цепочкой, «Пропустить», «Забрать доработку», примечания, «Подтвердить»
утверждающего и настройка, кто он. Кроме «Возврата депозита» — только у отеля с флагом
`memo_revisions_enabled` (§5.2): решает модуль.

Канон `memos_ack_api.py`: CSRF-щит `browser.require_json_same_origin`, личность —
`staff_auth.require_role` любого уровня, раздел выключен у отеля — 404. Кто вправе и в каком
статусе — модуль `memos` (`revising`, `revision_tasks`: ERR-MEMO-001 чужому, -002 не по статусу
или не в свою очередь, ERR-PLATFORM-002 `unchanged`, `self_assigned`, `not_a_member`,
`author_revises`, `unknown_template`).
- `POST …/{id}/revision/begin`, `…/complete` — «Сохранить редакцию», «Готово — передать
  дальше», «Сдать доработку»: окно подтверждения (`memo_confirm.js` с `{id}/revision`),
  действие `memo_revise`, без образца подписи. Текст закупки правит только её форма
  (`keep_purchase_text`, spec 0093 §4).
- `POST …/{id}/revision/files`, `…/files/{файл}/remove` — приложить файл к ещё не сданной редакции и
  убрать его: канон `memos_attachments_api.py` (CSRF-щит загрузки и право — до чтения тела), ответ —
  строка формы. Отказы — узел файлов, ERR-PLATFORM-002 `too_many_attachments`,
  `too_many_revision_files`, `unsent_attachments_full`.
- `POST …/{id}/revision/assign`, `…/skip`, `…/recall`, `…/note` — без подтверждения, как
  вопрос: не подпись.
- `POST …/{id}/revision/approval/begin`, `…/complete` — утверждающий, подписавший до правки,
  подтверждает показанную редакцию (`approving.py`: другая — ERR-MEMO-002 `outdated`). Ждали только
  его — записка идёт дальше, закупка узнаёт об этом той же транзакцией (`follow_step`), а пуши —
  те же, что после подписи (`push_next`).
- `POST …/templates/approvers` — менеджер, с паролем того, кто сохраняет (`memos_approvers.py`);
  флаг снят — 404.
Пуши (§8) — после ответа (`BackgroundTasks`): сбой службы пуша шаг не отменяет. Номер записки
в пуше, без заголовка (spec 0077 §9). В логах — только id (пишет модуль).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Final, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.memos import api as memos_api
from hospitality.platform import staff_auth
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import (
    budgets_purchase_memo,
    memos,
    memos_approvers,
    memos_push,
    memos_revision_files,
)
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal.browser import require_json_same_origin, require_upload_same_origin
from hospitality.staff_portal.memos import card_href
from hospitality.staff_portal.memos_actions_api import push_next
from hospitality.staff_portal.memos_attachments_api import read_file_part
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer, module_answer
from hospitality.staff_portal.team_api import require_grant_password

router = APIRouter(prefix="/{tenant_slug}/api/memos", tags=["staff-portal"])

_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)


class ReviseIntent(memos_api.RevisionDraft):
    """Новая редакция: текст, поля и номер открытой редакции (§5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["revise"] = "revise"


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: ReviseIntent


class CompleteBody(ConfirmAnswer):
    intent: ReviseIntent


class ApproveIntent(BaseModel):
    """Утверждающий: «Подтвердить» показанную редакцию (§5.2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["approve_revision"] = "approve_revision"
    revision: int = Field(ge=1)


class ApproveBeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: ApproveIntent


class ApproveCompleteBody(ConfirmAnswer):
    intent: ApproveIntent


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


async def _push_approvers(
    background: BackgroundTasks, staff: StaffContext, memo_id: uuid.UUID
) -> None:
    """Доработка закончилась без новой редакции: пока она шла, утверждающие подтвердить не могли и
    пуша о сданных в ней правках не получили; на доработке их список пуст."""
    waiting = (await memos_api.memo_participants(staff, memo_id)).approver_ids
    await _push(background, staff, memo_id, (waiting, rtexts.APPROVE_ASK))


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
        *(
            ([user_id], rtexts.changed_after("{number}", revision))
            for user_id, revision in saved.signed_before.items()
        ),
        (saved.approver_ids, rtexts.APPROVE_ASK),
        # Последними: метка у записки одна, и на экране останется то, что от человека ждут.
        ([saved.submitted_to_id], rtexts.PUSH_SUBMITTED),
        ([saved.handed_to_id], rtexts.PUSH_ASSIGNED),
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
    """Следующему — «Вам поручена доработка»; пропущен последний — записка снова на подписи, и
    утверждающим пора подтвердить то, что успели исправить."""
    staff = await _actor(request)
    following = await memos_api.skip_revision(staff, memo_id)
    await _push(background, staff, memo_id, ([following], rtexts.PUSH_ASSIGNED))
    await _push_approvers(background, staff, memo_id)
    return {"ok": True}


@router.post("/{memo_id:uuid}/revision/recall", summary="«Забрать доработку»")
async def recall(
    request: Request, memo_id: uuid.UUID, background: BackgroundTasks
) -> dict[str, bool]:
    staff = await _actor(request)
    turn = await memos_api.recall_revision(staff, memo_id)
    await _push(background, staff, memo_id, ([turn], rtexts.PUSH_RECALLED))
    await _push_approvers(background, staff, memo_id)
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


@router.post("/{memo_id:uuid}/revision/files", summary="Приложить файл к новой редакции")
async def attach(request: Request, memo_id: uuid.UUID) -> dict[str, str | bool]:
    require_upload_same_origin(request)
    staff = await memos.any_role(request)
    await memos.require_section(staff)
    await memos_api.check_revision_file(staff, memo_id)
    part = await read_file_part(request)
    attached = await memos_api.attach_revision_file(staff, memo_id, part.data, part.filename)
    staged = memos_api.StagedFile(
        id=attached.id, name=attached.name, size_bytes=attached.size_bytes
    )
    return memos_revision_files.staged_row(staff, memo_id, staged)


@router.post(
    "/{memo_id:uuid}/revision/files/{attachment_id:uuid}/remove",
    summary="Убрать файл, приложенный к новой редакции",
)
async def remove(request: Request, memo_id: uuid.UUID, attachment_id: uuid.UUID) -> dict[str, bool]:
    staff = await _actor(request)
    await memos_api.remove_revision_file(staff, memo_id, attachment_id)
    return {"ok": True}


@router.post("/{memo_id:uuid}/revision/approval/begin", summary="«Подтвердить»: окно")
async def begin_approval(
    request: Request, memo_id: uuid.UUID, body: ApproveBeginBody
) -> dict[str, str | None]:
    staff = await _actor(request)
    started = await memos_api.begin_revision_approval(staff, memo_id, body.intent.revision)
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/{memo_id:uuid}/revision/approval/complete", summary="«Подтвердить»: ключ или пароль")
async def complete_approval(
    request: Request, memo_id: uuid.UUID, body: ApproveCompleteBody, background: BackgroundTasks
) -> dict[str, str]:
    """Ждали только его — записка согласована или у следующего шага (§5.2): пуши и закупка — как
    после последней подписи."""
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    config = await memos.require_section(staff)
    before = (await memos_api.memo_participants(staff, memo_id)).current_stage
    status = await memos_api.complete_revision_approval(
        staff,
        memo_id,
        body.intent.revision,
        module_answer(request, body),
        on_step=budgets_purchase_memo.follow_step(config),
    )
    await push_next(background, staff, memo_id, before, status)
    return {"status": status.value}


@router.post("/templates/approvers", summary="Кто утверждает записки (spec 0095 §5.2)")
async def save_approvers(request: Request, body: memos_approvers.ApproversInput) -> dict[str, bool]:
    require_json_same_origin(request)
    staff = await _manager_role(request)
    config = await memos.require_section(staff)
    if not config.memo_revisions_enabled:
        raise HTTPException(status_code=404)
    await require_grant_password(request, staff, body.password)
    await memos_approvers.save(staff, body)
    return {"ok": True}
