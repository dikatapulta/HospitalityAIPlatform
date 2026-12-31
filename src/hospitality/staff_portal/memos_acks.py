"""«На ознакомление» на экранах записок (spec 0077 §13, #1371, PR 3 серии): блок черновика,
лист ознакомления на карточке и «Ознакомлен(а)» ознакомляемому, строки печатного листа и
ячейка реестра архива. Тексты — `memos_ack_texts.py`; действия — `memos_ack_api.py`.

Данные — только из карточки модуля: ознакомляемому модуль отдаёт лишь его строку (§13.4),
автору и подписантам — лист целиком. Автор и подписанты из списка выпадают при отправке,
поэтому своя строка в листе и значит «вошедший — ознакомляемый». Кнопка — подсказка:
отметку и «Напомнить» модуль проверяет ещё раз.
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_ack_texts as ack_texts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import confirmation_parts
from hospitality.staff_portal.memos_people import (
    Person,
    others,
    picker_row,
    row_name,
    row_position,
    search_key,
)

Status = memos_api.MemoStatus
Ack = memos_api.AcknowledgementRead
# Выдан после последней подписи или сразу без подписантов (§13.3).
_ISSUED: Final = (Status.APPROVED, Status.ISSUED)
# Ещё подписывают — лист ждёт; отказ, «на переделку» и отзыв его не выдадут — листа нет.
_BEFORE_ISSUE: Final = (Status.SIGNING, Status.QUESTION, Status.REVISING)


def is_reader(staff: StaffContext, card: memos_api.MemoCard) -> bool:
    """Вошедший видит запись как ознакомляемый: печати и листа целиком у него нет (§13.4)."""
    return any(row.user_id == staff.user_id for row in card.acknowledgements)


def can_print(staff: StaffContext, card: memos_api.MemoCard) -> bool:
    """Печать — отправленной записи и не ознакомляемому: черновик без номера и подписей,
    а лист несёт чужие отметки (§5.1, §13.4). Бухгалтер на шаге исполнения — участник, хотя бы
    записку выдали ему и на ознакомление: исполнение модуль отдаёт только участнику."""
    if card.sent_at is None or card.number is None:
        return False
    return not is_reader(staff, card) or card.execution is not None


async def draft_block(
    staff: StaffContext,
    config: TenantConfig,
    people: dict[uuid.UUID, Person],
    card: memos_api.MemoCard | None,
) -> dict[str, Any] | None:
    """Кнопка и окно «На ознакомление» черновика (§13.1, #1786): службы отеля целиком и любые
    действующие сотрудники; флаг отеля выключен — None, блока нет. Число у службы — коллеги
    в ней сейчас; кто именно получит, решает отправка (§13.2)."""
    if not config.memo_acknowledgements_enabled:
        return None
    services = set(card.ack_service_keys) if card is not None else set()
    chosen = set(card.ack_user_ids) if card is not None else set()
    colleagues = others(staff, people)
    service_rows: list[dict[str, Any]] = []
    for category in await requests_api.list_categories():
        members = [
            str(user_id) for user_id, person in colleagues if category.key in person.service_keys
        ]
        if members:
            service_rows.append(
                {
                    "key": category.key,
                    "label": category.name,
                    "size": len(members),
                    "search": search_key(category.name),
                    "members": " ".join(members),
                    "checked": category.key in services,
                }
            )
    # По имени, «BarFly» и «IT» — после русских, как на макете.
    service_rows.sort(key=lambda row: (row["label"][:1].isascii(), row["label"].casefold()))
    picker = ack_texts.ACK_PICKER
    return {
        "send_label": ack_texts.SEND_TO_ACK,
        "too_many": ack_texts.TOO_MANY,
        "texts": picker,
        # Служб с людьми нет — в окне сразу сотрудники, без переключателя.
        "tabs": (
            [("services", picker["services"]), ("people", picker["people"])] if service_rows else []
        ),
        "services": service_rows,
        "people": [
            {**picker_row(people, user_id, person), "checked": user_id in chosen}
            for user_id, person in colleagues
        ],
    }


def _method(row: Ack, zone: tzinfo) -> str:
    """Способ отметки теми же словами, что у подписи (§9, §4), с оговоркой о сбросе пароля."""
    if row.method is None:
        return ""
    parts = confirmation_parts(
        row.method,
        row.proof_status,
        password_reset_at=row.password_reset_at,
        key_reset_revoked_at=row.key_reset_revoked_at,
        key_bound_after_reset_at=row.key_bound_after_reset_at,
        mismatch=texts.BY_MISMATCH,
        zone=zone,
    )
    return "; ".join(part for part in parts if part)


def _ordered(rows: list[Ack], people: dict[uuid.UUID, Person]) -> list[Ack]:
    return sorted(rows, key=lambda row: row_name(people, row).casefold())


def _card_row(row: Ack, people: dict[uuid.UUID, Person], zone: tzinfo) -> dict[str, Any]:
    if row.acknowledged_at is not None:
        state = ack_texts.ACKED.format(when=format_local(row.acknowledged_at, zone))
    else:
        state = ack_texts.OPENED if row.opened_at is not None else ack_texts.NOT_OPENED
    return {
        "name": row_name(people, row),
        "position": row_position(people, row),
        "state": state,
        "done": row.acknowledged_at is not None,
        "method": _method(row, zone),
    }


def _remind(
    staff: StaffContext, card: memos_api.MemoCard, waiting: int, zone: tzinfo, now: datetime
) -> dict[str, Any] | None:
    """«Напомнить {n}» — только автору и пока есть не отметившие; до срока — неактивна, с
    временем прошлого напоминания (§13.5)."""
    if card.author_id != staff.user_id or not waiting:
        return None
    last = card.ack_reminded_at
    early = last is not None and now - last < memos_api.ACK_REMIND_INTERVAL
    return {
        "label": ack_texts.REMIND.format(count=waiting),
        "disabled": early,
        "note": (
            ack_texts.REMINDED.format(time=format_local(last, zone)[11:])
            if early and last is not None
            else None
        ),
    }


def card_block(
    staff: StaffContext,
    card: memos_api.MemoCard,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    now: datetime,
) -> dict[str, Any] | None:
    """Карточка (§13.4–13.5): ознакомляемому — «Ознакомлен(а)» или своя отметка; автору и
    подписантам — лист «N из M» после выдачи и список до неё. Списка нет — None."""
    rows = card.acknowledgements
    if not rows:
        return None
    if is_reader(staff, card):
        own = next(row for row in rows if row.user_id == staff.user_id)
        if own.acknowledged_at is None:
            return {"reader": True, "hint": ack_texts.READER_HINT, "button": ack_texts.ACK_BUTTON}
        when = format_local(own.acknowledged_at, zone)
        return {"reader": True, "done": ack_texts.READER_DONE.format(when=when)}
    if card.status in _ISSUED:
        done = sum(row.acknowledged_at is not None for row in rows)
        return {
            "title": ack_texts.SHEET_TITLE.format(done=done, total=len(rows)),
            "rows": [_card_row(row, people, zone) for row in _ordered(rows, people)],
            "remind": _remind(staff, card, len(rows) - done, zone, now),
        }
    if card.status in _BEFORE_ISSUE:
        return {
            "title": ack_texts.BEFORE_ISSUE.format(total=len(rows)),
            "rows": [
                {"name": row_name(people, row), "position": row_position(people, row)}
                for row in _ordered(rows, people)
            ],
        }
    return None


def paper_block(
    card: memos_api.MemoCard, people: dict[uuid.UUID, Person], zone: tzinfo
) -> dict[str, Any] | None:
    """«ЛИСТ ОЗНАКОМЛЕНИЯ» печатного листа и архива (§13.6) — у выданной записки; просмотров
    на бумаге нет: «не отметил(а)» и всё."""
    if card.status not in _ISSUED or not card.acknowledgements:
        return None
    return {
        "title": ack_texts.PRINT_TITLE,
        "rows": [
            {
                "name": row_name(people, row),
                "position": row_position(people, row),
                "state": (
                    ack_texts.PRINT_ACKED.format(when=format_local(row.acknowledged_at, zone))
                    if row.acknowledged_at is not None
                    else ack_texts.PRINT_NOT_ACKED
                ),
                "method": _method(row, zone),
            }
            for row in _ordered(card.acknowledgements, people)
        ],
    }


def register_cell(card: memos_api.MemoCard) -> str:
    """Колонка реестра архива «Ознакомлены» (§13.6): «n из m»; без выданного списка — пусто."""
    if card.status not in _ISSUED or not card.acknowledgements:
        return ""
    done = sum(row.acknowledged_at is not None for row in card.acknowledgements)
    return ack_texts.ARCHIVE_CELL.format(done=done, total=len(card.acknowledgements))
