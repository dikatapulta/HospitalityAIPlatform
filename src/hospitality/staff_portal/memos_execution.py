"""Записка с порядком — денежная и о выплате (spec 0117 §8, #1883, #1894): способ, названия шагов
и «ИСПОЛНЕНИЕ» на листе печати и в архиве.

Слова блока — константы проверки архива (`memos_archive_verify`): она сверяет ячейки листа с
доказательствами, и второй экземпляр разошёлся бы с ней. Экраны — `memos_execution_card.py`
(карточка и список), `memos_payment_draft.py` (черновик), `memos_route_settings.py` (настройка).
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.memo_routes_config import MemoRouteKind
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import confirmation_parts
from hospitality.staff_portal.memos_people import Person, row_titled_name

PAPER_TITLE: Final = "ИСПОЛНЕНИЕ"
PAPER_AS_OF: Final = "на {day}"
MISMATCH: Final = "подтверждение не сходится с этой отметкой"
HISTORY_CHANGED: Final = "История исполнения изменена в базе."
REGISTER_STEP: Final = "{title}: {state}"

State = memos_api.ExecutionState


def step_title(memo: memos_api.MemoSummary, stage: int | None) -> str | None:
    """Название шага порядка у строки листа с номером 11, 12, …; у этапа — None."""
    return memo.route_titles.get(stage) if stage is not None else None


def method_line(memo: memos_api.MemoSummary) -> str | None:
    if memo.payment_method is None:
        return None
    return verify.METHOD_LINE.format(method=verify.METHODS[memo.payment_method.value])


def step_state(step: memos_api.ExecutionStepRead) -> str:
    if step.done is None:
        return verify.NOT_EXECUTED
    if step.document is None:
        return verify.EXECUTED
    return verify.EXECUTED_BY.format(
        document=verify.DOCUMENTS[step.document.value], number=step.number
    )


def _corrections(
    execution: memos_api.ExecutionRead, step: memos_api.ExecutionStepRead
) -> list[str]:
    """«было № 118, исправлено: описка» — исправления действующей отметки по порядку."""
    if step.done is None:
        return []
    lines, number = [], step.done.number
    for mark in execution.history:
        corrected = mark.kind is memos_api.ExecutionKind.CORRECTED and mark.step_key == step.key
        if corrected and mark.seq > step.done.seq:
            lines.append(verify.CORRECTED_FROM.format(number=number, reason=mark.reason))
            number = mark.number
    return lines


def _taken_off(execution: memos_api.ExecutionRead) -> str | None:
    if execution.state is not State.CANCELLED:
        return None
    kind = memos_api.ExecutionKind.CANCELLED
    mark = next(mark for mark in execution.history if mark.kind is kind)
    return verify.TAKEN_OFF.format(reason=mark.reason)


def proof_parts(mark: memos_api.ExecutionMarkRead, zone: tzinfo) -> tuple[str, str]:
    """Чем подтверждена отметка и оговорка о сбросе пароля — листу и карточке."""
    return confirmation_parts(
        mark.method,
        mark.proof_status,
        password_reset_at=mark.password_reset_at,
        key_reset_revoked_at=mark.key_reset_revoked_at,
        key_bound_after_reset_at=mark.key_bound_after_reset_at,
        mismatch=MISMATCH,
        zone=zone,
    )


def _mark(mark: memos_api.ExecutionMarkRead | None, zone: tzinfo) -> dict[str, str]:
    """Кто, когда и чем подтвердил — подпись под ячейкой: ключ подписывает не их."""
    if mark is None:
        return {"who": "", "when": "", "method": ""}
    return {
        "who": ", ".join(part for part in (mark.signer_name, mark.signer_job_title) if part),
        "when": format_local(mark.marked_at, zone),
        "method": "; ".join(part for part in proof_parts(mark, zone) if part),
    }


def _hand_signs(
    card: memos_api.MemoCard, execution: memos_api.ExecutionRead, people: dict[uuid.UUID, Person]
) -> list[str]:
    """Чьи подписи рукой стоят на бумаге (п. 4.2 положения): люди шагов порядка — главный
    бухгалтер — и исполнители; шаг не отмечен — его название: кто исполнит, ещё неизвестно.
    У выплаты и банкета шаги порядка — все согласующие, за операцию отвечает последний из них."""
    steps = set(card.route_titles)
    if card.route_kind is not MemoRouteKind.PAYMENT:
        steps = {max(steps)}
    signed = [row_titled_name(people, row) for row in card.signatures if row.stage in steps]
    done = [
        " ".join(part for part in (step.done.signer_job_title, step.done.signer_name) if part)
        if step.done is not None
        else step.title
        for step in execution.steps
    ]
    return [*signed, *done]


def paper_block(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo, printed_at: datetime
) -> dict[str, Any] | None:
    """«ИСПОЛНЕНИЕ» листа согласованной записки (§8): шаг, что с ним, кто и когда; не отмечен —
    «не исполнено на {дата печати}». Ниже — строки собственноручных подписей: распечатка служит
    основанием выплаты; у снятой с исполнения их нет. Порядка нет — None."""
    execution = card.execution
    if execution is None:
        return None
    return {
        "title": PAPER_TITLE,
        "rows": [
            {
                "title": step.title,
                "state": step_state(step),
                "as_of": (
                    PAPER_AS_OF.format(day=format_local(printed_at, zone)[:10])
                    if step.done is None
                    else ""
                ),
                "corrections": _corrections(execution, step),
                **_mark(step.done, zone),
            }
            for step in execution.steps
        ],
        "taken_off": _taken_off(execution),
        "changed": None if execution.intact else HISTORY_CHANGED,
        "signs_title": dtexts.PAPER_SIGNS,
        "signs": (
            [] if execution.state is State.CANCELLED else _hand_signs(card, execution, people)
        ),
        "line": dtexts.PAPER_LINE,
    }


def register_cell(card: memos_api.MemoCard) -> str:
    """Столбец «Исполнение» реестра архива: на день скачивания; порядка нет — пусто."""
    if card.execution is None:
        return ""
    lines = [
        REGISTER_STEP.format(title=step.title, state=step_state(step))
        for step in card.execution.steps
    ]
    taken_off = _taken_off(card.execution)
    return "; ".join([*lines, taken_off] if taken_off else lines)
