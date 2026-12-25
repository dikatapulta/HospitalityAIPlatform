"""Вкладка «Хвосты» раздела «Передача смены» (spec 0103 §5, #1562): контекст шаблона.

Хвосты ведёт модуль `shift_handover` (`TailBoard`): здесь только вид — надписи видов и
исходов, суммы строкой бланка с валютой, время по поясу отеля, имена авторов истории и кнопки
по праву вошедшего. Красная строка «Гость выехал, хвост не закрыт» и счётчик у пункта меню —
у отеля с чтением Opera. Тексты экрана — запись
`docs/founder-review/2026-12-24-pr1820-tail-screen.md`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final
from zoneinfo import ZoneInfo

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform import staff_team
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal.handover_cash import amount

Kind = handover_api.TailKind
Outcome = handover_api.TailOutcome

KIND_LABELS: Final = {
    Kind.PAY_LATER: "Оплата потом",
    Kind.DEPOSIT: "Депозит",
    Kind.VALUABLES: "Ценности на хранении",
    Kind.FINE: "Штраф",
    Kind.LATE_CHECKOUT: "Поздний выезд",
    Kind.TRANSFER_UNPAID: "Трансфер не оплачен",
    Kind.PAYMENT_FAILING: "Оплата не проходит",
    Kind.OTHER: "Другое",
}
OUTCOME_LABELS: Final = {
    Outcome.PAID: "Оплачено",
    Outcome.RETURNED: "Возвращено гостю",
    Outcome.WRITTEN_OFF: "Списано",
    Outcome.MISTAKE: "Внесено по ошибке",
}
_FIELD_LABELS: Final = {
    "rooms": "номер",
    "kind": "вид",
    "amount": "сумма",
    "currency": "валюта",
    "text": "суть",
}
DEPARTED_LINE: Final = "Гость выехал, хвост не закрыт: {rooms} — {kind}"
TEXT_HINT: Final = "Коротко, без имени и телефона гостя. Номер карты программа скроет сама."


def money(value: Any, currency: str | None) -> str:
    """«15 000,00 KZT» — как на бланке, валюта кодом: итоги по валютам не смешиваются."""
    return f"{amount(value)}\u00a0{currency}" if value is not None and currency else ""


def _local(moment: datetime | None, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).strftime("%d.%m %H:%M") if moment is not None else ""


def _value(field: str | None, value: str | None) -> str:
    """«было/стало» истории: вид — подписью, сумма — строкой бланка."""
    if value is None:
        return "—"
    if field == "kind":
        try:
            return KIND_LABELS[Kind(value)]
        except ValueError:
            return value
    if field in ("amount", "currency") and " " in value:
        number, code = value.split(" ", 1)
        return money(number_value(number), code)
    return value


def number_value(text: str) -> Decimal | None:
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _event_line(event: handover_api.TailEventRead) -> str:
    kind = handover_api.TailEventKind
    if event.event is kind.OPENED:
        return f"записан{', ' + _value('amount', event.after) if event.after else ''}"
    if event.event is kind.CHANGED:
        label = _FIELD_LABELS.get(event.field or "", event.field or "")
        before, after = _value(event.field, event.before), _value(event.field, event.after)
        if event.field == "text" and event.before is None and event.after is None:
            return "изменена суть (текст стёрт)"
        return f"изменено — {label}: {before} → {after}"
    if event.event is kind.NOTE:
        return f"примечание: {event.text}" if event.text is not None else "примечание (стёрто)"
    if event.event is kind.CLOSED:
        label = OUTCOME_LABELS[event.outcome] if event.outcome else ""
        return f"закрыт: {label}{' (подтверждено)' if event.confirmed else ''}"
    if event.event is kind.REOPENED:
        return "открыт заново"
    return "текст стёрт по обращению гостя"


def _has_text(event: handover_api.TailEventRead) -> bool:
    """Есть ли в строке истории текст о госте: примечание, дописанное после стирания, — тоже."""
    return event.text is not None or (
        event.field == "text" and (event.before is not None or event.after is not None)
    )


def _tail(
    tail: handover_api.TailRead,
    zone: ZoneInfo,
    names: dict[uuid.UUID, str],
    board: handover_api.TailBoard,
) -> dict[str, Any]:
    open_ = tail.outcome is None
    return {
        "id": str(tail.id),
        "rooms": tail.rooms,
        "kind": tail.kind.value,
        "kind_label": KIND_LABELS[tail.kind],
        "money": money(tail.amount, tail.currency),
        "amount_input": amount(tail.amount),
        "currency": tail.currency or board.currency,
        "text": tail.text,
        "erasable": tail.text is not None or any(_has_text(event) for event in tail.events),
        "departed": tail.departed_open,
        "created": _local(tail.created_at, zone),
        "outcome": OUTCOME_LABELS[tail.outcome] if tail.outcome else None,
        "closed": _local(tail.closed_at, zone),
        "closed_by": names.get(tail.closed_by_user_id) if tail.closed_by_user_id else None,
        # Кнопки исходов: подтверждение — у «Возвращено», «Списано» и «Внесено по ошибке» с суммой.
        "actions": [
            {
                "outcome": outcome.value,
                "label": OUTCOME_LABELS[outcome],
                "confirm": outcome is Outcome.RETURNED
                or outcome is Outcome.WRITTEN_OFF
                or (outcome is Outcome.MISTAKE and tail.had_amount),
            }
            for outcome in Outcome
            if open_
            and (
                board.senior
                or not (
                    outcome is Outcome.WRITTEN_OFF
                    or (outcome is Outcome.MISTAKE and tail.had_amount)
                )
            )
        ],
        "history": [
            {
                "when": _local(event.at, zone),
                "who": names.get(event.actor_user_id, "сотрудник"),
                "what": _event_line(event),
            }
            for event in tail.events
        ],
    }


async def member_names(staff: StaffContext) -> dict[uuid.UUID, str]:
    """Имена сотрудников отеля — автору строки истории и листа исправления (#1563)."""
    return {
        member.user_id: member.display_name
        for member in await staff_team.list_tenant_members(staff.tenant_id)
    }


async def tails_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Контекст вкладки «Хвосты»: лист модуля в надписях экрана."""
    board = await handover_api.tail_board(staff)
    zone = config.tzinfo
    names = await member_names(staff)
    opened = [_tail(tail, zone, names, board) for tail in board.open]
    return {
        "tails_open": opened,
        "tails_closed": [_tail(tail, zone, names, board) for tail in board.closed],
        "tails_departed": [
            DEPARTED_LINE.format(rooms=tail["rooms"], kind=tail["kind_label"])
            for tail in opened
            if tail["departed"]
        ],
        "tails_totals": " · ".join(money(total.amount, total.currency) for total in board.totals),
        "tail_kinds": [(kind.value, label) for kind, label in KIND_LABELS.items()],
        "tail_currencies": (board.currency, *board.tail_currencies),
        "tail_currency": board.currency,
        "tail_senior": board.senior,
        "tail_text_hint": TEXT_HINT,
        "tail_limits": {
            "rooms": handover_api.MAX_ROOMS_CHARS,
            "text": handover_api.MAX_TAIL_TEXT_CHARS,
            "note": handover_api.MAX_TAIL_NOTE_CHARS,
        },
    }


def counts_for(staff: StaffContext, config: TenantConfig | None) -> bool:
    """Видит ли вошедший счётчик у «Передачи смены»: раздел модуля и его службы (§9)."""
    return (
        config is not None
        and config.shift_handover.enabled
        and config.pms_source == "opera_report"
        and (staff.is_reception or staff.role_key is StaffRole.MANAGER)
    )


async def departed_count(staff: StaffContext, config: TenantConfig | None) -> int:
    """Число у пункта меню: «Гость выехал, хвост не закрыт» (§5); раздела нет — 0."""
    if not counts_for(staff, config):
        return 0
    return await handover_api.count_departed_open()
