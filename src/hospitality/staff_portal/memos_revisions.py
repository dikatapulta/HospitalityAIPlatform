"""Доработка записки в кабинете (spec 0095 §5, §5.2, §8; #1397, #1957): «Изменить», «На
доработку» цепочкой, очередь, «Готово — передать дальше», «Сдать доработку», «Пропустить»,
«Забрать доработку», примечания, «Подтвердить» утверждающего.

Слово основателя 11.12 (комментарий в #1397, «Цепочкой, вместо «замка»»): поручивший выбирает
людей по порядку и каждому пишет, что исправить; правит тот, чья очередь, остальные видят
цепочку и пишут примечания. Слово основателя 31.12 (тело #1957): то же — у любой служебной записки,
а в форме правки — заголовок, текст и файлы (`memos_revision_files.py`). Право — модуль `memos`
(`revision_tasks`, `revising`, `approving`): здесь только показ, кнопка — подсказка, действие модуль
проверяет ещё раз. Ушедший из отеля исполнитель
(later pr1412-departed-chain-member): поручивший видит это у того, чья очередь, и пропускает
его сам — очередь не перескакивает молча.
"""

from __future__ import annotations

import uuid
from datetime import tzinfo
from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_deposit, memos_revision_files
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos_people import Person, others, person_name, picker_row

Status = memos_api.MemoStatus
# Шаги, на которых записку ещё правят (§5): после решения ГМ исполняется решённая редакция.
_REVISABLE_STEPS = (1, memos_deposit.STEP_DECIDE)


def can_revise(card: memos_api.MemoCard, config: TenantConfig, *, can_sign: bool) -> bool:
    """«Изменить» и «На доработку» — не ответивший получатель текущего этапа: у записки о возврате —
    шага проверки или решения (§5), у остальных служебных — любого, с флагом отеля (§5.2)."""
    if not can_sign or card.kind is not memos_api.MemoKind.MEMO:
        return False
    if memos_deposit.is_deposit(card):
        return card.deposit is not None and card.current_stage in _REVISABLE_STEPS
    return config.memo_revisions_enabled


def awaits_me(staff: StaffContext, card: memos_api.MemoCard) -> bool:
    """Утверждающий — вошедший, и правку после своей подписи он ещё не подтвердил (§5.2)."""
    return staff.user_id in card.unapproved_ids


def approval_block(
    staff: StaffContext, card: memos_api.MemoCard, *, can_sign: bool
) -> dict[str, Any] | None:
    """Панель «Подтвердить». Он же стоит и на текущем шаге — подпись под последней редакцией
    подтверждает её сама, второй кнопки нет."""
    if can_sign or not awaits_me(staff, card):
        return None
    return {
        "ask": rtexts.APPROVE_ASK.format(number=card.number),
        "hint": rtexts.APPROVE_HINT,
        "button": rtexts.APPROVE,
        "revision": card.revision,
    }


def status_text(card: memos_api.MemoCard, people: dict[uuid.UUID, Person]) -> str | None:
    """«На доработке — {кто}» на карточке; доработки нет — None (статус по `memos_deposit`)."""
    task = card.revision_task
    if card.status is not Status.REVISING or task is None:
        return None
    return rtexts.STATUS.format(name=person_name(people, task.editor_id))


def _fixed(config: TenantConfig, card: memos_api.MemoCard, *, title: bool, files: bool) -> str:
    """Чего правка не меняет — словами: зависит от вида записки (§5.2)."""
    banquet = memos_api.only_author_revises(card.route_kind) and not card.payout
    parts = (
        (not title, rtexts.FIXED_TITLE),
        (True, rtexts.FIXED_ROUTE),
        (banquet, rtexts.FIXED_BANQUET),
        (bool(card.acknowledgements), rtexts.FIXED_ACKS),
        (not files and config.memo_attachments_enabled, rtexts.FIXED_FILES),
    )
    return ", ".join(word for shown, word in parts if shown)


def _deposit_fields(staff: StaffContext, card: memos_api.MemoCard) -> dict[str, Any] | None:
    """Три поля «Возврата депозита»; расчёт — по нынешним правилам отеля (§3)."""
    if card.deposit is None:
        return None
    fields = card.deposit.fields
    return {
        "event_date": fields.event_date.isoformat(),
        "cancel_date": fields.cancel_date.isoformat(),
        "prepayment": str(fields.prepayment),
        "calc": memos_deposit.calc_line(card.deposit.calc),
        "calc_api": f"/staff/{staff.tenant_slug}/api/memos/deposit/calc",
        "labels": {
            "event_date": dtexts.EVENT_DATE,
            "cancel_date": dtexts.CANCEL_DATE,
            "prepayment": dtexts.PREPAYMENT,
        },
    }


def _edit_form(
    staff: StaffContext,
    config: TenantConfig,
    card: memos_api.MemoCard,
    *,
    purchase: bool,
    button: str,
    after: str | None,
) -> dict[str, Any] | None:
    """Форма новой редакции (§5, §5.2): заголовок, текст, файлы, у «Возврата депозита» — поля. Без
    флага у него правятся только текст и поля. Заголовок выплаты и банкета ведёт порядок, заголовок
    и текст закупки — «Бюджеты» (`purchase`); править нечего — None."""
    full = config.memo_revisions_enabled or not memos_deposit.is_deposit(card)
    files = memos_revision_files.edit_block(staff, config, card) if full else None
    if purchase and files is None:
        return None
    title = full and not purchase and not memos_api.only_author_revises(card.route_kind)
    fixed = _fixed(config, card, title=title, files=files is not None)
    masks = memos_deposit.is_deposit(card) or memos_api.only_author_revises(card.route_kind)
    return {
        "title": rtexts.EDIT_TITLE,
        "memo_title": card.title if title else None,
        "body": card.body,
        "locked": rtexts.PURCHASE_LOCKED if purchase else None,
        "base_revision": card.revision,
        "deposit": _deposit_fields(staff, card),
        "files": files,
        "no_card": dtexts.NO_CARD if masks else None,
        "hint": rtexts.EDIT_HINT.format(number=card.revision + 1, fixed=fixed),
        "after": after,
        "button": button,
        "labels": {"title": rtexts.TITLE, "body": rtexts.BODY, "cancel": rtexts.CANCEL},
        "title_max": memos_api.TITLE_MAX_CHARS,
        "body_max": memos_api.BODY_MAX_CHARS,
    }


def _assign_form(
    staff: StaffContext, card: memos_api.MemoCard, people: dict[uuid.UUID, Person]
) -> dict[str, Any] | None:
    """Окно «На доработку»: действующие сотрудники отеля, кроме вошедшего, — автор первым, затем
    его служб, ниже остальные (правило общее, без названия службы — NG-7), поиск (#1368). Записку о
    выплате и банкете дорабатывает только автор (§5.2): он ушёл из отеля — поручить некому, None."""
    author: list[dict[str, str]] = []
    own: list[dict[str, str]] = []
    rest: list[dict[str, str]] = []
    only_author = memos_api.only_author_revises(card.route_kind)
    for user_id, person in others(staff, people):
        if user_id == card.author_id:
            author.append(picker_row(people, user_id, person))
        elif not only_author:
            mine = bool(person.service_keys & staff.service_keys)
            (own if mine else rest).append(picker_row(people, user_id, person))
    groups = [
        {"title": title, "people": rows}
        for title, rows in (
            (rtexts.AUTHOR_FIRST, author),
            (rtexts.OWN_SERVICES, own),
            (rtexts.OTHER_PEOPLE, rest),
        )
        if rows
    ]
    if not groups:
        return None
    return {
        "title": rtexts.REWORK,
        "button": rtexts.SEND,
        "to_whom": rtexts.TO_WHOM,
        "groups": groups,
        "picker": {**texts.RECIPIENT_TEXTS, **dtexts.PICKER},
        "note_label": rtexts.STEP_NOTE,
        "order_hint": rtexts.ONLY_AUTHOR if only_author else rtexts.ORDER_HINT,
        "wait_hint": rtexts.WAIT_HINT,
        "note_max": memos_api.REVISION_NOTE_MAX_CHARS,
        "max": memos_api.MAX_REVISION_ASSIGNEES,
        "cancel": rtexts.CANCEL,
    }


def _step_state(
    step: memos_api.RevisionStepRead, task: memos_api.RevisionTaskRead, zone: tzinfo
) -> str:
    if step.done_at is not None:
        if step.revision is None:
            return rtexts.STEP_SKIPPED
        return rtexts.STEP_HANDED.format(number=step.revision)
    if step.user_id == task.editor_id:
        return rtexts.STEP_EDITING.format(when=format_local(task.turn_since, zone))
    return rtexts.STEP_WAITING


def _task(
    staff: StaffContext,
    config: TenantConfig,
    card: memos_api.MemoCard,
    task: memos_api.RevisionTaskRead,
    people: dict[uuid.UUID, Person],
    *,
    purchase: bool,
) -> dict[str, Any]:
    """Открытая доработка: кто поручил, цепочка с заданиями и чья очередь; исполнителю, чья
    очередь, — форма правки; поручившему — «Пропустить» и «Забрать доработку»."""
    me, zone = staff.user_id, config.tzinfo
    steps = sorted(task.steps, key=lambda step: step.position)
    mine = next((step for step in steps if step.user_id == me), None)
    editor = person_name(people, task.editor_id)
    assigner = person_name(people, task.assigned_by_id)
    # Кто после того, чья очередь; нет — он последний: сдача и пропуск закрывают доработку.
    following = next(
        (step for step in steps if step.done_at is None and step.user_id != task.editor_id),
        None,
    )
    edit = None
    if task.editor_id == me:
        button, after = (
            (rtexts.SUBMIT, rtexts.LAST_HINT.format(name=assigner))
            if following is None
            else (
                rtexts.HAND_ON,
                rtexts.NEXT_HINT.format(name=person_name(people, following.user_id)),
            )
        )
        edit = _edit_form(staff, config, card, purchase=purchase, button=button, after=after)
    leads = task.assigned_by_id == me
    turn_person = people.get(task.editor_id)
    return {
        "title": rtexts.TASK_TITLE,
        "assigned": rtexts.ASSIGNED.format(
            name=assigner, when=format_local(task.assigned_at, zone)
        ),
        "mine": (
            rtexts.ASSIGNED_TO_ME.format(name=assigner, note=mine.note)
            if mine is not None and mine.note
            else None
        ),
        "turn": rtexts.TURN.format(name=editor),
        "steps": [
            {
                "line": rtexts.STEP_LINE.format(
                    position=step.position, name=person_name(people, step.user_id)
                ),
                "note": step.note,
                "state": _step_state(step, task, zone),
                "current": step.done_at is None and step.user_id == task.editor_id,
            }
            for step in steps
        ],
        "edit": edit,
        "waiting": rtexts.NOT_YOUR_TURN if mine is not None and task.editor_id != me else None,
        "gone": (
            rtexts.GONE.format(name=editor)
            if leads and (turn_person is None or not turn_person.active)
            else None
        ),
        "skip": (
            {
                "label": rtexts.SKIP,
                "confirm": (
                    rtexts.SKIP_CONFIRM if following is not None else rtexts.SKIP_LAST_CONFIRM
                ).format(name=editor),
            }
            if leads
            else None
        ),
        "recall": ({"label": rtexts.RECALL, "confirm": rtexts.RECALL_CONFIRM} if leads else None),
        "can_note": leads or mine is not None,
    }


def _notes(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> list[dict[str, str]]:
    return [
        {
            "line": rtexts.NOTE_LINE.format(
                name=person_name(people, note.author_id), when=format_local(note.created_at, zone)
            ),
            "text": note.text,
        }
        for note in card.revision_notes
    ]


def card_block(
    staff: StaffContext,
    config: TenantConfig,
    card: memos_api.MemoCard,
    people: dict[uuid.UUID, Person],
    *,
    can_sign: bool,
    purchase: bool,
) -> dict[str, Any] | None:
    """Доработка на карточке: правка и поручение получателю этапа, открытая цепочка, примечания;
    нечего показать — None. `purchase` — под запиской закупка бюджета (spec 0093 §4)."""
    if card.kind is not memos_api.MemoKind.MEMO:
        return None
    revisable = can_revise(card, config, can_sign=can_sign)
    task = (
        _task(staff, config, card, card.revision_task, people, purchase=purchase)
        if card.status is Status.REVISING and card.revision_task is not None
        else None
    )
    notes = _notes(card, people, config.tzinfo)
    edit = (
        _edit_form(staff, config, card, purchase=purchase, button=rtexts.SAVE, after=None)
        if revisable
        else None
    )
    if edit is None and task is None and not notes:
        return None
    return {
        "edit_button": rtexts.EDIT,
        "edit": edit,
        # Править нечего (закупка без файлов) — и поручать нечего.
        "assign": _assign_form(staff, card, people) if edit is not None else None,
        # Без флага окно открывает прежняя кнопка под текстом (`dock_words`).
        "assign_button": None if config.memo_revisions_enabled else rtexts.ASSIGN,
        "task": task,
        "notes_title": rtexts.NOTES,
        "notes_hint": rtexts.NOTES_HINT,
        "notes": notes,
        "note_form": (
            {
                "label": rtexts.NOTE_ADD,
                "button": rtexts.NOTE_ADD,
                "max": memos_api.REVISION_NOTE_MAX_CHARS,
            }
            if task is not None and task["can_note"]
            else None
        ),
        "messages": rtexts.MESSAGES,
    }


def dock_words(revision: dict[str, Any] | None, config: TenantConfig) -> dict[str, Any] | None:
    """Слова панели получателя (§5.2): «На доработку» и «Вернуть автору» с пояснениями вместо «На
    переделку» — у отеля с флагом доработки. Без него — None: кнопку «На переделку» называет
    подписанное отелем положение о записках, и до его новой редакции слова прежние."""
    if not config.memo_revisions_enabled:
        return None
    assign = revision["assign"] if revision is not None else None
    return {
        "rework": {"button": rtexts.REWORK, "hint": rtexts.REWORK_HINT} if assign else None,
        "return": {"button": rtexts.RETURN, "hint": rtexts.RETURN_HINT},
        "comment": rtexts.COMMENT_LABEL,
        "comment_required": rtexts.COMMENT_REQUIRED,
        "decision_hint": rtexts.DECISION_HINT,
    }
