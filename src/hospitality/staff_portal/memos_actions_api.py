"""Действия записок (spec 0077 §3, §4, §6; #936, PR 4б-2 и 5б; этапы — #1278): черновик,
отзыв, вопрос и ответ, «Напомнить» (§14.4, #1381), «на основе», черновик объяснительной и
«Дополнить», действия под именем через окно подтверждения. Требование объяснения —
`memos_demands_api.py`.

Канон `memo_signature_api.py`: CSRF-щит `browser.require_json_same_origin`, личность —
`staff_auth.require_role` любого уровня, раздел выключен у отеля — 404. Кто вправе
действие и в каком статусе — модуль `memos` (ERR-MEMO-001 чужому, -002 не по статусу,
-003 без образца подписи). Действие под именем — два шага, как окно подтверждения:
`begin` (действие → вызов и параметры `navigator.credentials.get`, None — ключей нет)
и `complete` (ответ ключа или пароль кабинета → новый статус); отказ подтверждения —
ERR-AUTH-017, бюджет пароля — ERR-AUTH-006. Пуш тому, чья теперь очередь, уходит после
ответа (`BackgroundTasks`): сбой службы пуша шаг не отменяет. В логах — только id.

Записка «О закупке» у отеля с бюджетами (spec 0093 §4) — пара закупки: отправка, ответ, отзыв
и «на основе» ведут её в той же транзакции (`budgets_purchase_memo`), а общий черновик её не
пишет и не правит — на то форма закупки.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import BaseModel, ConfigDict

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import (
    budgets_purchase_memo,
    memos,
    memos_deposit,
    memos_execution_api,
    memos_push,
    memos_waiting,
)
from hospitality.staff_portal import memos_ack_texts as ack_texts
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.memos import card_href
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer, module_answer

router = APIRouter(prefix="/{tenant_slug}/api/memos", tags=["staff-portal"])


class IntentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: memos_api.MemoIntent


class CompleteBody(ConfirmAnswer):
    intent: memos_api.MemoIntent


async def _actor(request: Request) -> StaffContext:
    return (await _actor_and_hotel(request))[0]


async def _actor_and_hotel(request: Request) -> tuple[StaffContext, TenantConfig]:
    """CSRF и личность — до всего; затем раздел у отеля: выключен — 404."""
    require_json_same_origin(request)
    staff = await memos.any_role(request)
    return staff, await memos.require_section(staff)


def _push(
    background: BackgroundTasks,
    staff: StaffContext,
    memo_id: uuid.UUID,
    user_ids: Collection[uuid.UUID],
    body: str,
) -> None:
    background.add_task(
        memos_push.notify, staff.tenant_id, memo_id, user_ids, body, url=card_href(staff, memo_id)
    )


async def push_next(
    background: BackgroundTasks,
    staff: StaffContext,
    memo_id: uuid.UUID,
    stage_before: int | None,
    status: memos_api.MemoStatus,
) -> None:
    """Пуш тому, чья теперь очередь (§3, #1278): получателям нового этапа «ждёт подписи»,
    ГМ записки о возврате — «ждёт вашего решения» (spec 0095 §8), автору — решение, выданным
    на ознакомление — «Вам на ознакомление» (§13.3), бухгалтерии — «ждёт исполнения» (spec 0117
    §5); поданная
    объяснительная — адресату своим текстом (§9). Подпись на этапе, где ещё ждут других
    (этап не сменился), пуша не даёт: те свой уже получили. О возврате и отказе узнают и
    подписавшие раньше (#1871) — кроме автора и того, кто вернул или отказал.

    Ветку выбирает `status` — что дало само действие под блокировкой записки, а не статус,
    перечитанный после commit: два получателя последнего этапа подписали почти разом — оба
    перечитали бы `approved`, и автор с ознакомляемыми (до 300) получили бы пуш дважды."""
    who = await memos_api.memo_participants(staff, memo_id)
    if who.kind is memos_api.MemoKind.EXPLANATION:
        if who.addressee_id is not None:
            _push(background, staff, memo_id, [who.addressee_id], texts.PUSH_EXPLANATION)
    elif status is memos_api.MemoStatus.SIGNING:
        if who.current_stage != stage_before and who.waiting_ids:
            body = memos_deposit.step_push(who) or texts.PUSH_SIGN
            _push(background, staff, memo_id, who.waiting_ids, body)
    elif status in (
        memos_api.MemoStatus.APPROVED,
        memos_api.MemoStatus.REJECTED,
        memos_api.MemoStatus.RETURNED,
    ):
        _push(background, staff, memo_id, [who.author_id], texts.PUSH_DECIDED)
        if status in texts.PUSH_SIGNED_CLOSED:
            told = (who.author_id, staff.user_id)
            signed = [user_id for user_id in who.signed_ids if user_id not in told]
            body = texts.PUSH_SIGNED_CLOSED[status].format(number=who.number)
            _push(background, staff, memo_id, signed, body)
    # Выдача ознакомления (§13.3): после последней подписи или отправкой без подписантов.
    if status in (memos_api.MemoStatus.APPROVED, memos_api.MemoStatus.ISSUED):
        body = ack_texts.PUSH_ACK.format(number=who.number)
        _push(background, staff, memo_id, who.ack_waiting_ids, body)
    # Согласованную денежную записку исполняют (spec 0117 §5): последним — метка у записки одна,
    # и у автора-кассира на экране останется то, что от него ждут.
    if status is memos_api.MemoStatus.APPROVED and who.executor_ids:
        body = etexts.PUSH_EXECUTE.format(number=who.number)
        memos_execution_api.push_executors(background, staff, memo_id, who.executor_ids, body)


@router.post("/drafts", summary="Новый черновик записки")
async def create_draft(request: Request, body: memos_api.MemoDraftInput) -> dict[str, str]:
    staff, config = await _actor_and_hotel(request)
    budgets_purchase_memo.refuse_purchase_template(config, body.template_key)
    memo_id = await memos_api.create_draft(staff, body)
    return {"id": str(memo_id), "href": card_href(staff, memo_id)}


@router.post("/{memo_id:uuid}/draft", summary="Сохранить свой черновик")
async def update_draft(
    request: Request, memo_id: uuid.UUID, body: memos_api.MemoDraftInput
) -> dict[str, str]:
    staff, config = await _actor_and_hotel(request)
    budgets_purchase_memo.refuse_purchase_template(config, body.template_key)
    await memos_api.update_draft(
        staff, memo_id, body, on_saved=budgets_purchase_memo.keep_purchase_text
    )
    return {"id": str(memo_id), "href": card_href(staff, memo_id)}


@router.post("/explanations", summary="Новая объяснительная: по требованию или адресату")
async def create_explanation(
    request: Request, body: memos_api.ExplanationDraftInput
) -> dict[str, str]:
    staff = await _actor(request)
    memo_id = await memos_api.create_explanation(staff, body)
    return {"id": str(memo_id), "href": card_href(staff, memo_id)}


@router.post("/{memo_id:uuid}/explanation", summary="Сохранить свой черновик объяснительной")
async def update_explanation(
    request: Request, memo_id: uuid.UUID, body: memos_api.ExplanationText
) -> dict[str, str]:
    staff = await _actor(request)
    await memos_api.update_explanation(staff, memo_id, body)
    return {"id": str(memo_id), "href": card_href(staff, memo_id)}


@router.post("/{memo_id:uuid}/supplement", summary="«Дополнить» свою поданную объяснительную")
async def supplement(
    request: Request, memo_id: uuid.UUID, body: memos_api.ExplanationText
) -> dict[str, str]:
    staff = await _actor(request)
    new_id = await memos_api.create_supplement(staff, memo_id, body)
    return {"id": str(new_id), "href": card_href(staff, new_id)}


@router.post("/{memo_id:uuid}/withdraw", summary="Отозвать свою записку")
async def withdraw(request: Request, memo_id: uuid.UUID) -> dict[str, bool]:
    staff, config = await _actor_and_hotel(request)
    await memos_api.withdraw(staff, memo_id, on_step=budgets_purchase_memo.follow_step(config))
    return {"ok": True}


@router.post("/{memo_id:uuid}/question", summary="Вопрос автору — получатель своего этапа")
async def question(
    request: Request, memo_id: uuid.UUID, body: memos_api.MemoText, background: BackgroundTasks
) -> dict[str, bool]:
    """Без окна подтверждения: вопрос записку не двигает и не закрывает (§3.4)."""
    staff = await _actor(request)
    await memos_api.ask_question(staff, memo_id, body)
    who = await memos_api.memo_participants(staff, memo_id)
    _push(background, staff, memo_id, [who.author_id], texts.PUSH_QUESTION)
    return {"ok": True}


@router.post("/{memo_id:uuid}/answer", summary="Ответ автора на вопрос")
async def answer(
    request: Request, memo_id: uuid.UUID, body: memos_api.MemoText, background: BackgroundTasks
) -> dict[str, bool]:
    staff = await _actor(request)
    asker = await memos_api.answer_question(staff, memo_id, body)
    _push(background, staff, memo_id, [asker], texts.PUSH_ANSWERED)
    return {"ok": True}


@router.post("/{memo_id:uuid}/remind", summary="«Напомнить» подписантам, автору или бухгалтерии")
async def remind(
    request: Request, memo_id: uuid.UUID, background: BackgroundTasks
) -> dict[str, bool]:
    """Раз в день отеля на шаг записки (§14.4); повтор — ERR-MEMO-002."""
    staff = await _actor(request)
    sent = await memos_api.remind(staff, memo_id)
    for user_ids, body in memos_waiting.reminder_pushes(sent):
        _push(background, staff, memo_id, user_ids, body)
    return {"ok": True}


@router.post("/{memo_id:uuid}/based-on", summary="Новая записка на основе возвращённой")
async def based_on(request: Request, memo_id: uuid.UUID) -> dict[str, str]:
    staff = await _actor(request)
    made = await memos_api.create_based_on(
        staff, memo_id, on_copied=budgets_purchase_memo.copy_fields(staff)
    )
    # Уже созданная раньше и отправленная (sec#62) — её карточка: правки отправленной нет.
    href = card_href(staff, made.id) + ("/edit" if made.draft else "")
    return {"id": str(made.id), "href": href}


@router.post("/{memo_id:uuid}/begin", summary="Окно подтверждения: начать действие")
async def begin(request: Request, memo_id: uuid.UUID, body: IntentBody) -> dict[str, str | None]:
    staff = await _actor(request)
    started = await memos_api.begin_action(staff, memo_id, body.intent)
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/{memo_id:uuid}/complete", summary="Окно подтверждения: ответ ключа или пароль")
async def complete(
    request: Request, memo_id: uuid.UUID, body: CompleteBody, background: BackgroundTasks
) -> dict[str, str]:
    staff, config = await _actor_and_hotel(request)
    answer = module_answer(request, body)
    before = (await memos_api.memo_participants(staff, memo_id)).current_stage
    status = await memos_api.complete_action(
        staff,
        memo_id,
        body.intent,
        answer,
        on_step=budgets_purchase_memo.follow_step(config),
    )
    await push_next(background, staff, memo_id, before, status)
    return {"status": status.value}
