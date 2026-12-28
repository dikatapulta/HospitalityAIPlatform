"""Исполнение записки с порядком на экранах (spec 0117 §5, #1883, #1894): статус в списке и на
карточке, шаги бухгалтерии в «Пути подписей», блок «Исполнение» с историей и кнопки: «Исполнено»,
«Исправить номер», «Снять отметку», «Снять с исполнения».

Данные — `MemoCard.execution` модуля: ознакомляемому он его не отдаёт. Право кнопки — подсказка,
действие проверяет модуль ещё раз (`executing.py`). Лист печати и архив — `memos_execution.py`.
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_deposit, memos_execution
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import confirmation_line
from hospitality.staff_portal.memos_people import Person, person_name

State = memos_api.ExecutionState
Kind = memos_api.ExecutionKind
Step = memos_api.ExecutionStepRead
Mark = memos_api.ExecutionMarkRead
# «28.12» — день без года: «ждём с 28.12».
_DAY: Final = 5


def _day(moment: datetime, zone: tzinfo) -> str:
    return format_local(moment, zone)[:_DAY]


def status_text(memo: memos_api.MemoSummary, zone: tzinfo | None = None) -> str:
    """Статус записи: у денежной с порядком — где исполнение (§5); `zone` — карточка, там ещё и
    с какого дня ждём. На бумаге «Статус» прежний (`memos_deposit.status_text`, §8)."""
    status = memos_deposit.status_text(memo)
    execution = memo.execution
    if execution is None:
        return status
    if execution.state is State.DONE:
        return etexts.STATUS_DONE
    if execution.state is State.CANCELLED:
        return etexts.STATUS_CANCELLED
    if zone is None or execution.waiting_since is None:
        return etexts.STATUS_WAITING.format(status=status, step=execution.step_title)
    return etexts.STATUS_WAITING_SINCE.format(
        status=status, step=execution.step_title, day=_day(execution.waiting_since, zone)
    )


def status_key(memo: memos_api.MemoSummary) -> str:
    """Цвет статуса: снятая с исполнения — как отозванная, иначе — статус записки."""
    if memo.execution is not None and memo.execution.state is State.CANCELLED:
        return memos_api.MemoStatus.WITHDRAWN.value
    return memo.status.value


def on_step(people: dict[uuid.UUID, Person], ids: list[uuid.UUID]) -> str:
    """Кто на шаге: должностью, без неё — именем (как в выборе получателей, #1368)."""
    titles = (
        (user_id, people[user_id].job_title if user_id in people else None) for user_id in ids
    )
    return ", ".join(title or person_name(people, user_id) for user_id, title in titles)


def _marker(mark: Mark) -> str:
    return ", ".join(part for part in (mark.signer_name, mark.signer_job_title) if part)


def _done_text(step: Step) -> str:
    if step.document is None:
        return etexts.STEP_DONE
    document = verify.DOCUMENTS[step.document.value]
    return etexts.STEP_DONE_BY.format(document=document, number=step.number)


def _open_step(execution: memos_api.ExecutionRead) -> Step | None:
    return next((step for step in execution.steps if step.key == execution.step_key), None)


def _stopped_at(execution: memos_api.ExecutionRead) -> str | None:
    """Шаг, на котором записку сняли с исполнения."""
    if execution.state is not State.CANCELLED:
        return None
    return next(mark.step_key for mark in execution.history if mark.kind is Kind.CANCELLED)


def _step_state(execution: memos_api.ExecutionRead, step: Step, me: uuid.UUID) -> tuple[str, str]:
    """Вид шага для пути (done, now, bad, next) и слова о нём."""
    if step.done is not None:
        return "done", _done_text(step)
    if execution.state is State.CANCELLED:
        stopped = step.key == _stopped_at(execution)
        return ("bad", etexts.STATUS_CANCELLED) if stopped else ("next", etexts.STEP_NOT_DONE)
    if step.key == execution.step_key:
        mine = me in step.executor_ids
        return "now", etexts.STEP_WAITING_YOU if mine else etexts.STEP_WAITING
    return "next", etexts.STEP_NOT_YET


def waiting_on(card: memos_api.MemoCard) -> tuple[list[uuid.UUID], datetime] | None:
    """Люди открытого шага исполнения и с какого времени он ждёт; не ждёт — None."""
    execution = card.execution
    step = None if execution is None else _open_step(execution)
    if execution is None or step is None or execution.waiting_since is None:
        return None
    return step.executor_ids, execution.waiting_since


def path_items(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo, me: uuid.UUID
) -> list[dict[str, Any]]:
    """Шаги исполнения «Пути подписей» после подписей: кто отметил и когда, у кого сейчас.
    Кружок неотмеченного шага — буквы шага: людей на нём несколько."""
    if card.execution is None:
        return []
    items = []
    for step in card.execution.steps:
        state, text = _step_state(card.execution, step, me)
        done = step.done
        items.append(
            {
                "name": done.signer_name if done else on_step(people, step.executor_ids),
                "letters": done.signer_name if done else step.title,
                "stage": step.title,
                "state": state,
                "text": text,
                "when": format_local(done.marked_at, zone) if done else None,
            }
        )
    return items


def _corrections(execution: memos_api.ExecutionRead, step: Step, zone: tzinfo) -> list[str]:
    """«Было № 118, исправил(а) … 30.12: описка» — исправления действующей отметки."""
    if step.done is None:
        return []
    lines, number = [], step.done.number
    for mark in execution.history:
        if mark.kind is Kind.CORRECTED and mark.step_key == step.key and mark.seq > step.done.seq:
            lines.append(
                etexts.CORRECTED.format(
                    number=number,
                    who=mark.signer_job_title or mark.signer_name,
                    day=_day(mark.marked_at, zone),
                    reason=mark.reason,
                )
            )
            number = mark.number
    return lines


def _method(mark: Mark, zone: tzinfo) -> str:
    """Чем подтверждено, когда — теми же словами, что у строки листа подписей."""
    return confirmation_line(memos_execution.proof_parts(mark, zone), mark.marked_at, zone)


def _history(execution: memos_api.ExecutionRead, zone: tzinfo) -> list[dict[str, str]]:
    """Все отметки по порядку — есть, что показать сверх шагов: исправляли, снимали. Иначе пусто:
    шаги уже сказали то же самое."""
    if all(mark.kind is Kind.DONE for mark in execution.history):
        return []
    titles = {step.key: step.title for step in execution.steps}
    rows = []
    for mark in execution.history:
        what = etexts.HISTORY_WHAT[mark.kind]
        if mark.number is not None:
            what = etexts.HISTORY_NUMBER.format(what=what, number=mark.number)
        if mark.reason is not None:
            what = etexts.HISTORY_REASON.format(what=what, reason=mark.reason)
        rows.append(
            {
                "line": etexts.HISTORY_LINE.format(
                    when=format_local(mark.marked_at, zone),
                    step=titles.get(mark.step_key, mark.step_key),
                    what=what,
                    who=_marker(mark),
                ),
                "method": _method(mark, zone),
            }
        )
    return rows


def _may_fix(step: Step, me: uuid.UUID) -> bool:
    """Исправить номер и снять отметку: кто её ставил; его на шаге больше нет — нынешние люди."""
    if step.done is None:
        return False
    marker = step.done.user_id
    return marker == me or (me in step.executor_ids and marker not in step.executor_ids)


def _number_label(step: Step) -> str | None:
    return None if step.document is None else etexts.NUMBER_LABELS[step.document.value]


def _form(kind: memos_api.ExecutionKind, step: Step, button: str, hint: str) -> dict[str, Any]:
    """Форма с причиной; поле номера — только у «Исправить номер»."""
    return {
        "kind": kind.value,
        "step": step.key,
        "id": f"execution-{kind.value}-{step.key}",
        "button": button,
        "hint": hint,
        "number_label": _number_label(step) if kind is Kind.CORRECTED else None,
        "number": step.number,
    }


def _forms(execution: memos_api.ExecutionRead, me: uuid.UUID) -> list[dict[str, Any]]:
    """Формы с причиной, положенные вошедшему: исправить номер, снять отметку последнего
    отмеченного шага, снять с исполнения — человеку открытого, пока деньги не выданы."""
    forms: list[dict[str, Any]] = []
    marked = [step for step in execution.steps if step.done is not None]
    for step in marked:
        if step.document is not None and _may_fix(step, me):
            forms.append(_form(Kind.CORRECTED, step, etexts.CORRECT_BUTTON, etexts.CORRECT_HINT))
    # Шаг убрали из настройки — людей на нём нет, и открыть его заново нельзя.
    if marked and execution.state is not State.CANCELLED and marked[-1].executor_ids:
        last = marked[-1]
        if _may_fix(last, me):
            hint = etexts.REOPEN_HINT.format(step=last.title)
            forms.append(_form(Kind.REOPENED, last, etexts.REOPEN_BUTTON, hint))
    opened = _open_step(execution)
    paid = any(step.document is not None for step in marked)
    if opened is not None and me in opened.executor_ids and not paid:
        forms.append(_form(Kind.CANCELLED, opened, etexts.CANCEL_BUTTON, etexts.CANCEL_HINT))
    return forms


def _ask(card: memos_api.MemoCard, execution: memos_api.ExecutionRead, step: Step) -> str:
    """Что сделать на шаге; у выплаты и людей банкета до выдачи денег — начислить: способа оплаты
    у такой записки нет, цепочка у неё одна."""
    if step.document is not None:
        return etexts.ASK[step.document.value]
    paid = any(item.document is not None and item.done is not None for item in execution.steps)
    if card.payment_method is None and not paid:
        return etexts.ASK_ACCRUAL
    return etexts.ASK[None].format(step=step.title)


def _mark_form(card: memos_api.MemoCard, me: uuid.UUID) -> dict[str, Any] | None:
    """«Исполнено» в панели карточки — человеку открытого шага."""
    execution = card.execution
    step = None if execution is None else _open_step(execution)
    if execution is None or step is None or me not in step.executor_ids:
        return None
    return {
        "kind": Kind.DONE.value,
        "step": step.key,
        "ask": _ask(card, execution, step),
        "number_label": _number_label(step),
        "button": etexts.DONE_BUTTON,
    }


def card_block(
    staff: StaffContext, card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> dict[str, Any] | None:
    """Блок «Исполнение» карточки (§5) и кнопки вошедшего; порядка нет, записка ещё не
    согласована или видна ему только на ознакомление — None."""
    execution = card.execution
    if execution is None:
        return None
    me = staff.user_id
    rows = []
    for step in execution.steps:
        state, text = _step_state(execution, step, me)
        done = step.done
        rows.append(
            {
                "title": step.title,
                "who": _marker(done) if done else on_step(people, step.executor_ids),
                "state": text,
                "done": state == "done",
                "corrections": _corrections(execution, step, zone),
                "method": _method(done, zone) if done else "",
            }
        )
    cancelled = next((mark for mark in execution.history if mark.kind is Kind.CANCELLED), None)
    forms = _forms(execution, me)
    return {
        "title": etexts.TITLE,
        "rows": rows,
        "cancelled": (
            {
                "line": etexts.CANCELLED_LINE.format(reason=cancelled.reason),
                "who": _marker(cancelled),
                "method": _method(cancelled, zone),
            }
            if cancelled is not None
            else None
        ),
        "history_title": etexts.HISTORY_TITLE,
        "history": _history(execution, zone),
        "changed": None if execution.intact else etexts.HISTORY_CHANGED,
        "mark": _mark_form(card, me),
        "forms": forms,
        "texts": {"reason": etexts.REASON_LABEL, "close": etexts.CLOSE_BUTTON},
        "limits": {
            "number": memos_api.DOCUMENT_NUMBER_MAX_CHARS,
            "reason": memos_api.EXECUTION_REASON_MAX_CHARS,
        },
    }
