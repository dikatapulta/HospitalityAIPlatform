"""«Мои поручения» в «Служебных записках» (spec 0095 §5.1, #1621): доработки, которые сотрудник
поручил и которые поручили ему, — разделами «Не исполнено» и «Исполнено».

Слово основателя 17.12 (тело #1621): главбух отдаёт записки на исправление сотрудникам
бухгалтерии, и они «сортируются по разделам „исполнено“ и „не исполнено“, и она может заходить
смотреть». Состояние и право — модуль `memos` (`list_assignments`): здесь только показ. Строка
открывает карточку записки; исполненная — на своей редакции (`#revision-k`, `memo_card.html`).
Пропущенные, забранные и отозванные поручения не исполнены и не ждут — их нет ни в одном
разделе, история остаётся на карточке. Тексты — запись founder-review PR #1629.
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.staff_portal import memos, memos_waiting
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos_people import Person, directory, person_name

State = memos_api.AssignmentState

INTRO: Final = (
    "Доработки записок, которые вы поручили и которые поручили вам. Нажмите на строку, "
    "чтобы открыть записку."
)
OPEN_TITLE: Final = "Не исполнено"
DONE_TITLE: Final = "Исполнено"
OPEN_EMPTY: Final = "Неисполненных поручений нет."
DONE_EMPTY: Final = "Исполненных поручений пока нет."
TO: Final = "Кому: {name}"
FROM: Final = "От: {name}"
ASSIGNED: Final = "поручено {when}"
MY_TURN: Final = "ваша очередь"
THEIR_TURN: Final = "правит сейчас"
DONE: Final = "исполнено {when} — редакция {number}"


def _who(item: memos_api.AssignmentRead, me: uuid.UUID, people: dict[uuid.UUID, Person]) -> str:
    """Поручивший видит, кому поручил; исполнитель — от кого."""
    if item.assigned_by_id == me:
        return TO.format(name=person_name(people, item.assignee_id))
    return FROM.format(name=person_name(people, item.assigned_by_id))


def _queue(item: memos_api.AssignmentRead, me: uuid.UUID) -> str:
    """Очередь открытого поручения: чья она сейчас или ещё не дошла."""
    if not item.turn:
        return rtexts.STEP_WAITING
    return MY_TURN if item.assignee_id == me else THEIR_TURN


def _row(
    staff: StaffContext,
    item: memos_api.AssignmentRead,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    now: datetime,
) -> dict[str, Any]:
    me = staff.user_id
    href = memos.card_href(staff, item.memo_id)
    parts = [_who(item, me, people), ASSIGNED.format(when=format_local(item.assigned_at, zone))]
    waiting = None
    if item.state is State.DONE:
        assert item.done_at is not None and item.revision is not None
        href += f"#revision-{item.revision}"
        when = format_local(item.done_at, zone)
        parts.append(DONE.format(when=when, number=item.revision))
    else:
        parts.append(_queue(item, me))
        waiting = memos_waiting.label(item.assigned_at, now)
    return {
        "href": href,
        "number": item.number or "",
        "title": item.title,
        "line": " · ".join(parts),
        "note": rtexts.TASK_NOTE.format(note=item.note) if item.note else None,
        "waiting": waiting,
    }


async def page_context(staff: StaffContext, zone: tzinfo) -> dict[str, Any]:
    """Контекст вкладки (`memo_assignments.html`): «Не исполнено» — дольше ждущие сверху,
    «Исполнено» — свежие сверху."""
    items = await memos_api.list_assignments(staff)
    people = await directory(staff) if items else {}
    now = utc_now()
    pending = sorted(
        (item for item in items if item.state is State.OPEN), key=lambda item: item.assigned_at
    )
    done = sorted(
        (item for item in items if item.state is State.DONE),
        key=lambda item: item.done_at or item.assigned_at,
        reverse=True,
    )
    return {
        **await memos.tabs_context(staff, memos.ASSIGNMENTS_TAB),
        "intro": INTRO,
        "sections": [
            {
                "key": "open",
                "title": OPEN_TITLE,
                "empty": OPEN_EMPTY,
                "rows": [_row(staff, item, people, zone, now) for item in pending],
            },
            {
                "key": "done",
                "title": DONE_TITLE,
                "empty": DONE_EMPTY,
                "rows": [_row(staff, item, people, zone, now) for item in done],
            },
        ],
    }
