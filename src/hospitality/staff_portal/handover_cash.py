"""Экран «Касса» раздела «Передача смены» (spec 0103 §4, #1561): контекст шаблона и ответ JSON.

Включён флагом отеля `TenantConfig.shift_handover.enabled`; выключен — прежний ручной бланк
(`demo_handover.py`) работает как был. Считает модуль `shift_handover` (`SheetNumbers`): здесь
только вид — суммы строкой бланка («1 024 400,00», «тг»), надписи проверок нынешнего листа,
состояние передачи и кнопки по нему. Формул в шаблоне и скрипте страницы нет: скрипт шлёт
вписанное поле и ставит в ячейки то, что вернул сервер (`cells_payload`).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Final
from zoneinfo import ZoneInfo

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform.shift_handover_config import ShiftHandoverConfig
from hospitality.staff_portal import handover_pms, handover_signatures

_NBSP: Final = "\u00a0"
_STATUS_LABELS: Final = {
    handover_api.HandoverStatus.DRAFT: "Черновик",
    handover_api.HandoverStatus.FROZEN: "Зафиксирована",
    handover_api.HandoverStatus.CLOSED: "Закрыта — подписано на бумаге",
    handover_api.HandoverStatus.PAPER: "Передана на бумаге",
}
KINDS: Final = (
    (handover_api.SheetKind.MATCH, "Сходится"),
    (handover_api.SheetKind.MISMATCH, "Не сходится"),
)


def amount(value: Decimal | None) -> str:
    """«1 024 400,00» — неразрывные пробелы и запятая, как на бумажном бланке."""
    if value is None:
        return ""
    text = f"{abs(value):,.2f}".replace(",", _NBSP).replace(".", ",")
    return f"−{text}" if value < 0 else text


def tg(value: Decimal | None) -> str:
    return f"{amount(value)}{_NBSP}тг" if value is not None else ""


def _signed_tg(value: Decimal) -> str:
    return ("+" if value > 0 else "−") + tg(abs(value))


def whole(value: Decimal | int | None) -> str:
    return f"{int(value):,}".replace(",", _NBSP) if value is not None else ""


def _check(check: handover_api.Check | None, kind: str) -> dict[str, Any] | None:
    """Надписи проверок нынешнего бланка (§4)."""
    if check is None:
        return None
    if check.ok:
        text = "✓ сходится с учётом возврата" if kind == "card" else "✓ пересчёт = X-отчёт"
    elif kind == "card":
        text = f"✗ не объяснено: {_signed_tg(check.amount)}"
    else:
        word = "излишек" if check.amount > 0 else "недостача"
        text = f"✗ {word} {_signed_tg(check.amount)} к X-отчёту"
    return {"ok": check.ok, "text": text}


def _cells(numbers: handover_api.SheetNumbers) -> dict[str, str]:
    cells = {
        "pms_total": amount(numbers.pms_total),
        "pms_total_tg": tg(numbers.pms_total),
        "terminal_total": amount(numbers.terminal_total),
        "difference": tg(numbers.difference),
        "card_total": tg(numbers.card_total),
        "count_total": whole(numbers.count_total),
        "count_total_tg": tg(numbers.count_total),
        "bills": f"{numbers.bills}{_NBSP}шт." if numbers.count_total is not None else "",
        "cash_with_refund": tg(numbers.cash_with_refund),
    }
    for row in numbers.banks:
        cells[f"diff.{row.bank}"] = amount(row.difference)
    for cell in numbers.count:
        cells[f"sum.{cell.note}"] = whole(cell.amount)
    return cells


def _values(revision: handover_api.RevisionRead) -> dict[str, str]:
    values = {
        name: str(value) if isinstance(value, int) else amount(value)
        for name, value in revision.values.items()
    }
    values["note"] = revision.note
    for side, names in (("out", revision.signers_out), ("in", revision.signers_in)):
        for number, name in enumerate(names, start=1):
            values[f"{side}.{number}"] = name
    if revision.roster is not None:
        # Состав смены (#1564): строка подписи — выбор из списка, её значение — id.
        for side, ids in (("out", revision.roster.out), ("in", revision.roster.into)):
            for number, user_id in enumerate(ids, start=1):
                values[f"{side}.{number}"] = str(user_id) if user_id is not None else ""
    return values


def cells_payload(handover: handover_api.HandoverRead) -> dict[str, Any]:
    """Ответ на правку поля: вписанное строкой бланка, посчитанные ячейки и проверки."""
    numbers = handover.revision.numbers
    return {
        "values": _values(handover.revision),
        "cells": _cells(numbers) | handover_pms.mark_cells(handover.revision, handover.blank.banks),
        "checks": {
            "card": _check(numbers.card_check, "card"),
            "cash": _check(numbers.cash_check, "cash"),
        },
    }


def _local(moment: datetime | None, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).strftime("%H:%M %d.%m.%Y") if moment is not None else ""


def status_line(handover: handover_api.HandoverRead, zone: ZoneInfo) -> str:
    revision = handover.revision
    if revision.after_close and revision.frozen_at is None:
        return f"Исправление после закрытия — черновик редакции {revision.number}"
    parts = [_STATUS_LABELS[handover.status], f"редакция {revision.number}"]
    if revision.frozen_at is not None and handover.status is handover_api.HandoverStatus.FROZEN:
        parts[0] = f"Зафиксирована {_local(revision.frozen_at, zone)}"
    if handover.closed_at is not None:
        parts[0] = handover_signatures.closed_line(handover, zone) or (
            f"{parts[0]} {_local(handover.closed_at, zone)}"
        )
    if revision.content_sha256:
        parts.append(f"код {revision.content_sha256[:8]}")
    return " · ".join(parts)


def actions(
    handover: handover_api.HandoverRead, *, senior: bool, signatures: bool = False
) -> dict[str, bool]:
    """Какие кнопки показать по состоянию передачи и праву вошедшего; с подписями смены
    в программе (`signatures`, #1564) смену закрывают подписи, а не «Подписано на бумаге»."""
    status, revision = handover.status, handover.revision
    draft = (
        revision.frozen_at is None
        and status in (handover_api.HandoverStatus.DRAFT, handover_api.HandoverStatus.CLOSED)
        and (senior or not revision.after_close)
    )
    return {
        "edit": draft,
        "freeze": draft,
        "print": revision.frozen_at is not None,
        "reopen": status is handover_api.HandoverStatus.FROZEN,
        "sign_on_paper": status is handover_api.HandoverStatus.FROZEN and not signatures,
        "pass_on_paper": senior
        and status in (handover_api.HandoverStatus.DRAFT, handover_api.HandoverStatus.FROZEN),
        "correct": senior
        and status is handover_api.HandoverStatus.CLOSED
        and revision.frozen_at is not None,
    }


def sheet_context(
    handover: handover_api.HandoverRead, zone: ZoneInfo, *, senior: bool, signatures: bool = False
) -> dict[str, Any]:
    """Контекст бланка `_handover_cash.html` и панели над ним."""
    blank = handover.blank
    payload = cells_payload(handover)
    return {
        "handover": handover,
        "mismatch": handover.revision.kind is handover_api.SheetKind.MISMATCH,
        "kinds": KINDS,
        "banks": blank.banks,
        "denominations": [(note, whole(note)) for note in blank.denominations],
        "fiscal_cash_line": blank.fiscal_cash_line,
        "values": payload["values"],
        "cells": payload["cells"],
        "checks": payload["checks"],
        "status_line": status_line(handover, zone),
        "shift_title": f"{handover.shift_label}, {handover.shift_date:%d.%m.%Y}",
        "actions": actions(handover, senior=senior, signatures=signatures),
        "roster_mode": signatures,
        "pms": handover_pms.view(handover, zone, edit=actions(handover, senior=senior)["edit"]),
        "frozen": handover.revision.frozen_at is not None,
        "code": (handover.revision.content_sha256 or "")[:8],
    }


def previous_link(
    handover: handover_api.HandoverRead, config: ShiftHandoverConfig, now: datetime
) -> dict[str, str] | None:
    """Ссылка на прошлую смену с бланка идущей: в 08:05 ночной черновик дописывают и закрывают
    все, а не только старший, у которого есть «Прошлые смены»."""
    found = handover_api.previous_shift(config, handover.shift_date, handover.shift_key, now)
    if found is None:
        return None
    shift_date, shift = found
    return {
        "query": f"date={shift_date.isoformat()}&shift={shift.key}",
        "title": f"{shift.label}, {shift_date:%d.%m.%Y}",
    }


def history_rows(rows: list[handover_api.HandoverSummary]) -> list[dict[str, Any]]:
    """Строки списка прошлых смен: красная — остаток не ноль; пометка исправления — с итогом
    до него."""
    return [
        {
            "href_query": f"date={row.shift_date.isoformat()}&shift={row.shift_key}",
            "date": f"{row.shift_date:%d.%m.%Y}",
            "shift": row.shift_label,
            "status": "Смена передана" if row.signed_in_program else _STATUS_LABELS[row.status],
            "revision": row.revision or "",
            "card": tg(row.card_unexplained),
            "cash": tg(row.cash_difference),
            "red": row.red,
            "corrected": (
                "исправлено после закрытия; до исправления — по карте "
                f"{tg(row.card_unexplained_before) or '—'}, по наличным "
                f"{tg(row.cash_difference_before) or '—'}"
                if row.corrected_after_close
                else ""
            ),
        }
        for row in rows
    ]
