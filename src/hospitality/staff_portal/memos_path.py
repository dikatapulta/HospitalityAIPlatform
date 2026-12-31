"""Путь подписей записки шагами (spec 0077 §9, #1683): автор и каждый подписант по порядку
этапов — кто подписал, кого ждём, до кого ещё не дошла; у денежной записки с порядком дальше —
шаги исполнения (`memos_execution_card.path_items`, spec 0117 §5). Это сводка над текстом карточки
(`_memo_path.html`); комментарии, способ подтверждения и образцы подписи — в «Ходе записки»
ниже (`memos_card.sheet_groups`), их путь не повторяет.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import tzinfo
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.staff_portal import memos_deposit, memos_execution_card
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos_people import Person, row_name

Status = memos_api.MemoStatus
Response = memos_api.SignatureResponse
# Шагов больше — путь столбиком и на компьютере: в ряд имена уже не читаются (memo_desk.css).
ROW_STEPS: Final = 5
# Этап ещё собирает ответы: на вопросе и на доработке записка стоит на том же этапе.
_OPEN: Final = (Status.SIGNING, Status.QUESTION, Status.REVISING)


def initials(name: str) -> str:
    """Буквы кружка: «Данияр Ахметов» — «ДА»; имени нет — точка."""
    return "".join(word[0] for word in name.split()[:2]).upper() or "·"


def state(card: memos_api.MemoCard, row: memos_api.SignatureRead) -> str:
    """Вид шага: done — ответил, bad — вернул или отказал, now — ждём, next — не дошла."""
    if row.role is memos_api.SignatureRole.AUTHOR or row.response is Response.SIGNED:
        return "done"
    if row.response is not None:
        return "bad"
    return "now" if card.status in _OPEN and row.stage == card.current_stage else "next"


def steps(
    card: memos_api.MemoCard,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    response: Callable[[memos_api.MemoCard, memos_api.SignatureRead], str],
    *,
    signer_id: uuid.UUID | None,
    viewer_id: uuid.UUID,
) -> dict[str, Any] | None:
    """Шаги пути; `signer_id` — вошедший (`viewer_id`), чья сейчас очередь подписать (кнопки у
    него внизу), иначе None. Подписантов нет (объяснительная, «на ознакомление») — пути нет."""
    ordered = sorted(card.signatures, key=lambda row: -1 if row.stage is None else row.stage)
    if not any(row.stage is not None for row in ordered):
        return None
    # Утверждающий, чьей кнопки ждёт правка после его подписи (spec 0095 §5.2), — на своём последнем
    # подписанном шаге: записка стоит и у него.
    unapproved = {
        row.user_id: row for row in ordered if row.user_id in card.unapproved_ids and row.signed_at
    }
    items: list[dict[str, Any]] = []
    for row in ordered:
        name = row_name(people, row)
        asked = unapproved.get(row.user_id) is row
        step = "now" if asked else state(card, row)
        mine = step == "now" and row.user_id == signer_id and not asked
        text = _your_turn(card) if mine else response(card, row)
        if asked:
            text = rtexts.PATH_APPROVE if row.user_id == viewer_id else rtexts.PATH_AWAITING
        items.append(
            {
                "name": name,
                "initials": initials(name),
                "stage": (
                    texts.ROLE[row.role]
                    if row.stage is None
                    else memos_deposit.stage_title(card, row.stage)
                ),
                "state": step,
                "text": text,
                # Под «Ждём подтверждения» время прежней подписи читалось бы как подтверждение.
                "when": format_local(row.signed_at, zone) if row.signed_at and not asked else None,
            }
        )
    items += [
        {**item, "initials": initials(item["letters"])}
        for item in memos_execution_card.path_items(card, people, zone, viewer_id)
    ]
    # Телефон подписывает словами не все шаги (memo_desk.css), а те, на которых записка
    # стоит; таких нет (согласована, отозвана) — последний ответивший, у черновика — первый.
    current = [item for item in items if item["state"] in ("now", "bad")]
    answered = [item for item in items if item["state"] == "done"]
    for item in current or answered[-1:] or items[:1]:
        item["focus"] = True
    return {"title": texts.PATH_TITLE, "steps": items, "column": len(items) > ROW_STEPS}


def _your_turn(card: memos_api.MemoCard) -> str:
    """Своя очередь: подпись, а на шаге «Решение» записки о возврате — решение."""
    if memos_deposit.is_deposit(card) and card.current_stage == memos_deposit.STEP_DECIDE:
        return texts.WAITING_YOUR_DECISION
    return texts.WAITING_YOU
