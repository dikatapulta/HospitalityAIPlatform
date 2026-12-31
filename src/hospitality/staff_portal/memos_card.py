"""Контекст карточки записки с ходом по этапам и формы черновика (spec 0077 §3, §5, §9;
#936, PR 4б-2 и 4б-3; этапы — #1278). Список слева и вкладки реестра — `memos_list`, путь
подписей шагами — `memos_path`. Ответ и способ подтверждения строки листа отсюда берёт и
печать (`memos_print`). Объяснительная (PR 5б) — та же карточка со своими статусом, кнопками
и строками (`memos_explanations`).

Данные — только через `modules/memos/api.py`: участника, статус и этап проверяет модуль
(чужая запись — ERR-MEMO-001, 404). Здесь — что показать вошедшему: имена и службы
участников, строки листа текстами §9 и кнопки, которые ему положены по роли в записи.
Право кнопки — подсказка: действие проверяет модуль ещё раз.
"""

from __future__ import annotations

import uuid
from datetime import tzinfo
from typing import Any, Final

from fastapi import HTTPException

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_config import PURCHASE_TEMPLATE_KEY
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.staff_portal import (
    budgets,
    budgets_purchase_memo,
    memos_acks,
    memos_archive,
    memos_attachments,
    memos_banquet_event,
    memos_banquets,
    memos_deposit,
    memos_execution,
    memos_execution_card,
    memos_explanations,
    memos_path,
    memos_payment_draft,
    memos_payout_draft,
    memos_revision_history,
    memos_revisions,
    memos_waiting,
)
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import (
    base_path,
    confirm_context,
    confirmation_line,
    confirmation_parts,
    format_on,
    sample_view,
)
from hospitality.staff_portal.memos_people import (
    Person,
    directory,
    participant_name,
    person_name,
    recipient_groups,
    row_name,
)

Status = memos_api.MemoStatus
Role = memos_api.SignatureRole
Kind = memos_api.MemoKind
Response = memos_api.SignatureResponse

# Просмотров на карточке — последние столько; остальные — числом.
VIEWS_SHOWN: Final = 50
# На доработке (spec 0095 §5) записка стоит, как на вопросе: шаг ждёт, автор может отозвать.
_OPEN: Final = (Status.SIGNING, Status.QUESTION, Status.REVISING)


def to_whom(memo: memos_api.MemoSummary, people: dict[uuid.UUID, Person]) -> str:
    """«Кому»: у объяснительной — адресат, у записки — получатели последнего этапа (§5.1);
    на карточке и в архиве подписавший назван снимком подписи (#1335), в реестре — нынешним."""
    if memo.addressee_id is not None:
        return person_name(people, memo.addressee_id)
    signatures = memo.signatures if isinstance(memo, memos_api.MemoCard) else ()
    return ", ".join(
        participant_name(people, signatures, user_id) for user_id in memo.final_recipient_ids
    )


def response_text(card: memos_api.MemoCard, row: memos_api.SignatureRead) -> str:
    """Ответ строки листа (§9): получатель без ответа — ждём, ещё не дошла или закрыта раньше."""
    if row.role is Role.AUTHOR:
        return texts.EXPLANATION_SENT if card.kind is Kind.EXPLANATION else texts.SENT
    if row.response is Response.SIGNED:
        return memos_deposit.signed_text(card, row)
    if row.response is Response.RETURNED:
        return texts.RETURNED
    if row.response is Response.REJECTED:
        return texts.REJECTED
    if card.status is Status.DRAFT:
        return ""
    if card.status in _OPEN:
        return texts.WAITING if row.stage == card.current_stage else texts.NOT_YET
    return texts.CLOSED_BEFORE


def method_parts(row: memos_api.SignatureRead, zone: tzinfo) -> tuple[str, str]:
    """Способ подтверждения строки листа и оговорка о сбросе пароля (§9, §4); подписи
    нет — пусто. Печать ставит дату и время отдельно, поэтому здесь их нет."""
    if row.signed_at is None or row.method is None:
        return "", ""
    return confirmation_parts(
        row.method,
        row.proof_status,
        password_reset_at=row.password_reset_at,
        key_reset_revoked_at=row.key_reset_revoked_at,
        key_bound_after_reset_at=row.key_bound_after_reset_at,
        mismatch=texts.BY_MISMATCH,
        zone=zone,
    )


def method_line(row: memos_api.SignatureRead, zone: tzinfo) -> str:
    """Способ подтверждения строки листа на карточке — с датой и временем."""
    if row.signed_at is None or row.method is None:
        return ""
    return confirmation_line(method_parts(row, zone), row.signed_at, zone)


def stage_groups(
    rows: list[memos_api.SignatureRead],
) -> list[tuple[int | None, list[memos_api.SignatureRead]]]:
    """Строки листа по этапам: автор — без этапа и первым, затем этапы по возрастанию."""
    groups: dict[int | None, list[memos_api.SignatureRead]] = {}
    for row in sorted(rows, key=lambda row: -1 if row.stage is None else row.stage):
        groups.setdefault(row.stage, []).append(row)
    return list(groups.items())


def sheet_groups(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> list[dict[str, Any]]:
    """Ход записки (`_memo_sheet.html`): автор, затем «Этап N» — текстами §9."""
    return [
        {
            "title": memos_deposit.stage_title(card, stage) if stage is not None else None,
            "rows": [
                {
                    "name": row_name(people, row),
                    "services": people[row.user_id].services if row.user_id in people else "",
                    "role": texts.ROLE[row.role],
                    "response": response_text(card, row),
                    "remark": row.comment,
                    "method": method_line(row, zone),
                    "revision": "; ".join(memos_revision_history.row_tags(card, row, zone)),
                    "sample": sample_view(row.sample.drawing) if row.sample else None,
                }
                for row in rows
            ],
        }
        for stage, rows in stage_groups(card.signatures)
    ]


def question_rows(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> list[dict[str, Any]]:
    """Окошко «Вопросы к записке» (§3.4) по времени вопроса — рядом с запиской, не её часть:
    ни в ходе записки, ни на печати их нет (слово основателя 03.12, PR #1280)."""
    return [
        {
            "question_line": texts.QUESTION_LINE.format(
                name=person_name(people, question.asked_by_id),
                when=format_local(question.asked_at, zone),
            ),
            "question": question.question,
            "answer_line": (
                texts.ANSWER_LINE.format(
                    name=person_name(people, card.author_id),
                    when=format_local(question.answered_at, zone),
                )
                if question.answered_at is not None
                else None
            ),
            "answer": question.answer,
        }
        for question in card.questions
    ]


def _actions(staff: StaffContext, card: memos_api.MemoCard) -> dict[str, bool]:
    """Кнопки вошедшего по его роли в записи, статусу и этапу (§3); у объяснительной
    решения нет, а поданную автор дополняет (§6). Своя строка — нынешнего этапа: у главбуха
    на шагах 1 и 3 записки о возврате их две (later pr1410-two-steps-sign-button)."""
    me = staff.user_id
    is_author = card.author_id == me
    explanation = card.kind is Kind.EXPLANATION
    mine = next(
        (
            row
            for row in card.signatures
            if row.user_id == me and row.role is Role.SIGNER and row.stage == card.current_stage
        ),
        None,
    )
    return {
        "edit": is_author and card.status is Status.DRAFT,
        "send": is_author and card.status is Status.DRAFT,
        "withdraw": is_author and card.status in (Status.DRAFT, *_OPEN),
        "based_on": is_author
        and (
            (card.status is Status.RETURNED and card.banquet_closed is None)
            or memos_banquets.replaceable(card)
        ),
        "sign": card.status is Status.SIGNING and mine is not None and mine.response is None,
        "answer": is_author and card.status is Status.QUESTION,
        "supplement": explanation and is_author and card.status is Status.SUBMITTED,
    }


def _open_question(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person]
) -> dict[str, str] | None:
    """Вопрос без ответа (§3.4): автору — кто и о чём спросил; None — вопроса нет."""
    if card.status is not Status.QUESTION or not card.questions:
        return None
    question = card.questions[-1]
    name = person_name(people, question.asked_by_id)
    return {
        "asked": texts.QUESTION_ASKED.format(name=name),
        "text": question.question,
        "hint": texts.ANSWER_HINT.format(name=name),
    }


async def card_context(
    staff: StaffContext, memo_id: uuid.UUID, config: TenantConfig
) -> dict[str, Any]:
    """Карточка записи участнику (§5): текст, ход по этапам, вопросы, просмотры."""
    card, zone = await memos_api.get_memo(staff, memo_id), config.tzinfo
    people = await directory(staff)
    views = sorted(card.views, key=lambda view: view.viewed_at, reverse=True)
    path = base_path(staff.tenant_slug)
    explanation = card.kind is Kind.EXPLANATION
    author = participant_name(people, card.signatures, card.author_id)
    reminder = memos_waiting.reminder(staff, card, people, zone, utc_now())
    actions = _actions(staff, card)
    deposit = memos_deposit.card_block(staff, card, people, zone, can_sign=actions["sign"])
    # Доработка (spec 0095 §5–§5.2): формы и цепочка, слова панели, «Подтвердить» утверждающего.
    revision = memos_revisions.card_block(
        staff,
        config,
        card,
        people,
        can_sign=actions["sign"],
        purchase=await budgets_purchase_memo.is_purchase(card),
    )
    words = memos_revisions.dock_words(revision, config)
    confirm = confirm_context(staff)
    if words is not None:
        confirm["confirm_messages"] = {
            **confirm["confirm_messages"],
            "comment_required": words["comment_required"],
        }
    return {
        **confirm,
        **await memos_explanations.card_extras(staff, card, zone),
        "memo_id": str(card.id),
        "kind": texts.KIND[card.kind],
        "number": card.number,
        "title": card.title,
        "body": card.body,
        "status": (
            memos_revisions.status_text(card, people)
            or memos_execution_card.status_text(card, zone)
        ),
        "status_key": memos_execution_card.status_key(card),
        "author": author,
        "deposit": deposit,
        "revision": revision,
        "dock_words": words,
        "approval": memos_revisions.approval_block(staff, card, can_sign=actions["sign"]),
        "history": memos_revision_history.card_block(staff, card, people, zone),
        "addressee": to_whom(card, people),
        "sent": format_local(card.sent_at, zone) if card.sent_at else None,
        "based_on": (
            {
                "href": f"{path}/{card.based_on_id}",
                "label": texts.BASED_ON[card.kind],
                "number": card.based_on_number,
            }
            if card.based_on_id is not None and card.based_on_number
            else None
        ),
        "content_changed": not card.content_intact,
        "content_changed_text": memos_attachments.content_changed_text(card),
        "attachments": memos_revision_history.card_files(staff, card, zone),
        "path": memos_path.steps(
            card,
            people,
            zone,
            response_text,
            signer_id=staff.user_id if actions["sign"] else None,
            viewer_id=staff.user_id,
        ),
        "sheet": sheet_groups(card, people, zone),
        # Денежная записка с порядком (spec 0117 §5): способ, ход исполнения и кнопки бухгалтерии.
        "payment_method": memos_execution.method_line(card),
        "execution": memos_execution_card.card_block(staff, card, people, zone),
        # Записка банкета (spec 0117 §6): мероприятие, расчёт, три записки автора и отказ соседней.
        "banquet": memos_banquets.card_block(staff, card),
        "banquet_manage": memos_banquet_event.manage_block(staff, card),
        "banquet_rejected": memos_banquets.rejected_line(card),
        # Мероприятие изменили или отменили и какая записка вместо этой (§6, #1902).
        "closed": memos_banquet_event.closed_block(staff, card, zone),
        "questions": question_rows(card, people, zone),
        "chat_title": texts.CHAT_TITLE,
        "chat_hint": texts.CHAT_HINT,
        "open_question": _open_question(card, people),
        # Спросившему вместо «Ждём ответа автора» — строка с возрастом и «Напомнить» (§14.4).
        "waiting_answer": (
            texts.WAITING_ANSWER
            if card.status is Status.QUESTION and card.author_id != staff.user_id and not reminder
            else None
        ),
        "reminder": reminder,
        "views": [
            {"name": person_name(people, view.user_id), "when": format_local(view.viewed_at, zone)}
            for view in views[:VIEWS_SHOWN]
        ],
        "views_total": card.views_total,
        "archive_lines": [
            memos_archive.card_line(export, people, zone) for export in card.archive_exports
        ],
        "acks": memos_acks.card_block(staff, card, people, zone, utc_now()),
        "actions": actions,
        # Подписанту — полоса бюджета закупки (spec 0093 §8, `budgets_purchase_memo.card_strip`).
        "is_signer": any(
            row.user_id == staff.user_id and row.role is Role.SIGNER for row in card.signatures
        ),
        "send_label": texts.SEND_EXPLANATION if explanation else texts.SEND_TO_SIGNERS,
        "sign_request": ((deposit or {}).get("request") or texts.SIGN_REQUEST).format(
            author=author
        ),
        "action_texts": {
            "sign": texts.ACTION_SIGN,
            "question": texts.ACTION_QUESTION,
            "return": texts.ACTION_RETURN,
            "reject": texts.ACTION_REJECT,
            "comment": words["comment"] if words else texts.COMMENT_LABEL,
            "answer_label": texts.ANSWER_LABEL,
            "answer_button": texts.ANSWER_BUTTON,
        },
        "decision_hint": words["decision_hint"] if words else texts.DECISION_HINT,
        "decision_hint_title": texts.DECISION_HINT_TITLE,
        "comment_placeholder": texts.COMMENT_PLACEHOLDER,
        "edit_href": f"{path}/{card.id}/edit",
        "supplement_href": f"{path}/{card.id}/supplement",
        "supplement_button": texts.SUPPLEMENT,
        # Печать — отправленной (черновик без номера и подписей) и не ознакомляемому: лист
        # несёт чужие отметки (§13.4, memos_print).
        "print_href": f"{path}/{card.id}/print" if memos_acks.can_print(staff, card) else None,
        "print_button": texts.PRINT_BUTTON,
        "comment_max": memos_api.COMMENT_MAX_CHARS,
    }


async def own_draft(staff: StaffContext, memo_id: uuid.UUID) -> memos_api.MemoCard:
    """Свой черновик для формы правки; чужая или уже отправленная — 404, как неизвестный
    адрес. Вид решает форма: записка — `draft_context`, объяснительная —
    `memos_explanations.draft_context`."""
    card = await memos_api.get_memo(staff, memo_id)
    if card.author_id != staff.user_id or card.status is not Status.DRAFT:
        raise HTTPException(status_code=404)
    return card


async def draft_context(
    staff: StaffContext, config: TenantConfig, card: memos_api.MemoCard | None
) -> dict[str, Any]:
    """Форма черновика записки: новая (`card` None) или правка своего (`own_draft`)."""
    people = await directory(staff)
    draft: dict[str, Any] = {"id": None, "template_key": None, "title": "", "body": ""}
    chosen: set[uuid.UUID] = set()
    if card is not None:
        # «О закупке» у отеля с бюджетами пишет форма закупки (spec 0093 §4): старый черновик
        # не распорядителя открывается «Свободной формой», иначе его не сохранить.
        by_form = card.template_key == PURCHASE_TEMPLATE_KEY and budgets.section_on(config)
        draft = {
            "id": str(card.id),
            "template_key": None if by_form else card.template_key,
            "title": card.title,
            "body": card.body,
        }
        chosen = set(card.recipient_ids)
    groups = recipient_groups(staff, people, chosen)
    # Записка банкета (spec 0117 §6): шаблон, заголовок и порядок заданы, правится только текст.
    banquet = memos_banquets.draft_block(staff, config, card)
    deposit = None if banquet else memos_deposit.draft_block(staff, config, people, card)
    payout = banquet["payout"] if banquet else memos_payout_draft.draft_block(staff, config, card)
    return {
        **confirm_context(staff),
        "draft": draft,
        "recipient_groups": [
            {**group, "title": texts.STAGE.format(stage=group["stage"])} for group in groups
        ],
        "recipient_texts": texts.RECIPIENT_TEXTS,
        "picker_words": texts.PICKER_WORDS,
        "no_stages": texts.NO_STAGES,
        "send_to_signers": banquet["send"] if banquet else texts.SEND_TO_SIGNERS,
        "acks": (None if banquet else await memos_acks.draft_block(staff, config, people, card)),
        "deposit": deposit,
        "attachments": memos_attachments.draft_block(staff, config, card),
        "payment": None if banquet else memos_payment_draft.draft_block(config, card),
        "payout": payout,
        "banquet": banquet,
        "banquet_manage": memos_banquet_event.manage_block(staff, card)
        if banquet and card
        else None,
        "banquet_rejected": memos_banquets.rejected_line(card) if card is not None else None,
        "templates": [
            *([deposit["option"]] if deposit else []),
            *(payout["options"] if payout else []),
            *(
                []
                if banquet
                else await budgets_purchase_memo.template_options(
                    staff,
                    config,
                    [
                        {"key": item.key, "title": item.title, "body": item.body}
                        for item in config.memo_templates
                    ],
                )
            ),
        ],
        "free_form": texts.FREE_FORM,
        "template_confirm": texts.TEMPLATE_CONFIRM,
        "format_on": banquet is None and format_on(staff, config),
        "format_button": texts.FORMAT_BUTTON,
        "format_busy": texts.FORMAT_BUSY,
        "format_hint": texts.FORMAT_HINT,
        "format_result": texts.FORMAT_RESULT,
        "format_accept": texts.FORMAT_ACCEPT,
        "format_undo": texts.FORMAT_UNDO,
        "format_messages": texts.FORMAT_MESSAGES,
        "max_recipients": memos_api.MAX_RECIPIENTS,
        "title_max": memos_api.TITLE_MAX_CHARS,
        "body_max": memos_api.BODY_MAX_CHARS,
        "list_href": f"{base_path(staff.tenant_slug)}/mine",
    }
