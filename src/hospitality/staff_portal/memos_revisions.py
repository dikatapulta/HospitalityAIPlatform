"""Доработка записки о возврате депозита в кабинете (spec 0095 §5, §8; PR 4б серии #1397):
«Изменить», «Поручить доработку» цепочкой, очередь, «Готово — передать дальше», «Сдать
доработку», «Пропустить», «Забрать доработку», примечания.

Слово основателя 11.12 (комментарий в #1397, «Цепочкой, вместо «замка»»): поручивший выбирает
людей по порядку и каждому пишет, что исправить; правит тот, чья очередь, остальные видят
цепочку и пишут примечания. Право — модуль `memos` (`revision_tasks`, `revising`): здесь только
показ, кнопка — подсказка, действие модуль проверяет ещё раз. Ушедший из отеля исполнитель
(later pr1412-departed-chain-member): поручивший видит это у того, чья очередь, и пропускает
его сам — очередь не перескакивает молча.
"""

from __future__ import annotations

import uuid
from datetime import tzinfo
from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_deposit
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos_people import Person, others, person_name, picker_row

Status = memos_api.MemoStatus
# Шаги, на которых записку ещё правят (§5): после решения ГМ исполняется решённая редакция.
_REVISABLE_STEPS = (1, memos_deposit.STEP_DECIDE)


def can_revise(card: memos_api.MemoCard, *, can_sign: bool) -> bool:
    """«Изменить» и «Поручить доработку» — не ответивший получатель шага проверки или решения
    записки о возврате на подписи (§5)."""
    return (
        can_sign
        and memos_deposit.is_deposit(card)
        and card.deposit is not None
        and card.current_stage in _REVISABLE_STEPS
    )


def status_text(card: memos_api.MemoCard, people: dict[uuid.UUID, Person]) -> str | None:
    """«На доработке — {кто}» на карточке; доработки нет — None (статус по `memos_deposit`)."""
    task = card.revision_task
    if card.status is not Status.REVISING or task is None:
        return None
    return rtexts.STATUS.format(name=person_name(people, task.editor_id))


def _edit_form(
    staff: StaffContext, card: memos_api.MemoCard, button: str, after: str | None
) -> dict[str, Any]:
    """Форма новой редакции: текст и три поля шаблона (§5), расчёт — по нынешним правилам."""
    assert card.deposit is not None  # форма — только записке о возврате с полями
    fields = card.deposit.fields
    return {
        "title": rtexts.EDIT_TITLE,
        "body": card.body,
        "base_revision": card.revision,
        "event_date": fields.event_date.isoformat(),
        "cancel_date": fields.cancel_date.isoformat(),
        "prepayment": str(fields.prepayment),
        "calc": memos_deposit.calc_line(card.deposit.calc),
        "calc_api": f"/staff/{staff.tenant_slug}/api/memos/deposit/calc",
        "hint": rtexts.EDIT_HINT.format(number=card.revision + 1),
        "after": after,
        "button": button,
        "labels": {
            "body": rtexts.BODY,
            "event_date": dtexts.EVENT_DATE,
            "cancel_date": dtexts.CANCEL_DATE,
            "prepayment": dtexts.PREPAYMENT,
            "no_card": dtexts.NO_CARD,
            "cancel": rtexts.CANCEL,
        },
        "body_max": memos_api.BODY_MAX_CHARS,
    }


def _assign_form(staff: StaffContext, people: dict[uuid.UUID, Person]) -> dict[str, Any]:
    """«Поручить доработку»: действующие сотрудники отеля, кроме вошедшего, — сначала его
    служб, ниже остальные (правило общее, без названия службы — NG-7), поиск (#1368)."""
    own: list[dict[str, str]] = []
    rest: list[dict[str, str]] = []
    for user_id, person in others(staff, people):
        mine = bool(person.service_keys & staff.service_keys)
        (own if mine else rest).append(picker_row(people, user_id, person))
    groups = [
        {"title": title, "people": rows}
        for title, rows in ((rtexts.OWN_SERVICES, own), (rtexts.OTHER_PEOPLE, rest))
        if rows
    ]
    return {
        "button": rtexts.ASSIGN,
        "to_whom": rtexts.TO_WHOM,
        "groups": groups,
        "picker": {**texts.RECIPIENT_TEXTS, **dtexts.PICKER},
        "note_label": rtexts.STEP_NOTE,
        "order_hint": rtexts.ORDER_HINT,
        "wait_hint": rtexts.WAIT_HINT,
        "note_max": memos_api.REVISION_NOTE_MAX_CHARS,
        "max": memos_api.MAX_REVISION_ASSIGNEES,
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
    card: memos_api.MemoCard,
    task: memos_api.RevisionTaskRead,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
) -> dict[str, Any]:
    """Открытая доработка: кто поручил, цепочка с заданиями и чья очередь; исполнителю, чья
    очередь, — форма правки; поручившему — «Пропустить» и «Забрать доработку»."""
    me = staff.user_id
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
    if task.editor_id == me and card.deposit is not None:
        edit = (
            _edit_form(
                staff,
                card,
                rtexts.HAND_ON,
                rtexts.NEXT_HINT.format(name=person_name(people, following.user_id)),
            )
            if following is not None
            else _edit_form(staff, card, rtexts.SUBMIT, rtexts.LAST_HINT.format(name=assigner))
        )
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
        "waiting": rtexts.NOT_YOUR_TURN if mine is not None and edit is None else None,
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
    card: memos_api.MemoCard,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    *,
    can_sign: bool,
) -> dict[str, Any] | None:
    """Доработка на карточке записки о возврате: правка и поручение получателю шага, открытая
    цепочка, примечания; нечего показать — None."""
    if not memos_deposit.is_deposit(card):
        return None
    revisable = can_revise(card, can_sign=can_sign)
    task = (
        _task(staff, card, card.revision_task, people, zone)
        if card.status is Status.REVISING and card.revision_task is not None
        else None
    )
    notes = _notes(card, people, zone)
    if not revisable and task is None and not notes:
        return None
    return {
        "edit_button": rtexts.EDIT if revisable else None,
        "edit": _edit_form(staff, card, rtexts.SAVE, None) if revisable else None,
        "assign": _assign_form(staff, people) if revisable else None,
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
