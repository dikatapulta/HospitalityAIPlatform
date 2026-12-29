"""Листы печати передачи смены (spec 0103 §8, #1563): бланк обоих видов, пустой бланк, лист
«Исправление к передаче» и лист хвостов — контекст шаблонов `_handover_print_*.html`.

Бумага с подписями рукой — документ отеля, поэтому лист повторяет нынешний бланк, а полей ввода
на нём нет: только текст. Суммы и проверки — те же строки, что на экране «Касса»
(`handover_cash.py`), считает их модуль. Незаполненный возврат печатается «0,00 тг», как на
ручном бланке (#469): пустая клетка на подписанном листе читалась бы «забыли вписать».
Тексты листов — запись `docs/founder-review/` с датой 2026-12-25.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Final
from zoneinfo import ZoneInfo

from hospitality.modules.shift_handover import api as handover_api
from hospitality.platform.shift_handover_config import DEFAULT_DENOMINATIONS, ShiftHandoverConfig
from hospitality.staff_portal import handover_cash, handover_pms, handover_signatures
from hospitality.staff_portal.handover_cash import amount, tg, whole
from hospitality.staff_portal.handover_tails import KIND_LABELS as TAIL_LABELS
from hospitality.staff_portal.handover_tails import money

PLATE_DRAFT: Final = "ЧЕРНОВИК — не подписывать"
PLATE_TRIAL: Final = "ПРОБНЫЙ"
_SIDES: Final = (("out", "СМЕНУ СДАЛ"), ("in", "СМЕНУ ПРИНЯЛ"))
_KIND_LABELS: Final = dict(handover_cash.KINDS)
# Имя длиннее не входит в строку подписи одним кеглем с коротким.
_LONG_NAME: Final = 24
_WIDE_NOTE: Final = 10_000


def stamp(moment: datetime, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).strftime("%H:%M %d.%m.%Y")


def _counted(value: Decimal | None) -> str:
    """Итог пересчёта — целым, как на бланке; с тиынами в мелочи — полностью."""
    return whole(value) if value is None or value == value.to_integral_value() else amount(value)


def _plates(*, draft: bool, trial: bool) -> list[str]:
    return [text for text, shown in ((PLATE_DRAFT, draft), (PLATE_TRIAL, trial)) if shown]


def _signatures(
    names: Mapping[str, tuple[str, ...]], marks: Mapping[str, str]
) -> list[dict[str, Any]]:
    sides = []
    for key, title in _SIDES:
        rows = [
            {
                "number": number,
                "name": name,
                "long": len(name) > _LONG_NAME,
                "mark": marks.get(f"{key}.{number}", ""),
            }
            for number, name in enumerate(names[key], start=1)
        ]
        sides.append({"title": title, "rows": rows})
    return sides


def _count_columns(notes: tuple[int, ...]) -> dict[str, Any]:
    """Номиналы пересчёта; ширины столбцов бланка рассчитаны на нынешние купюры, другой
    набор отеля делит строку поровну."""
    return {
        "notes": [{"key": str(note), "label": whole(note)} for note in notes],
        "even": notes != DEFAULT_DENOMINATIONS,
        "wide": [note >= _WIDE_NOTE for note in notes],
    }


def filled_sheet(
    handover: handover_api.HandoverRead, zone: ZoneInfo, now: datetime
) -> dict[str, Any]:
    """Бланк редакции в её виде; черновик — с плашкой."""
    revision, numbers = handover.revision, handover.revision.numbers
    payload = handover_cash.cells_payload(handover)
    values, cells = payload["values"], payload["cells"]
    mismatch = revision.kind is handover_api.SheetKind.MISMATCH
    money_text = amount if mismatch else tg
    opera = handover_pms.view(handover, zone, edit=False)
    code = (revision.content_sha256 or "")[:8]
    return {
        "mismatch": mismatch,
        "plates": _plates(draft=revision.frozen_at is None, trial=handover.trial),
        "date": f"{handover.shift_date:%d.%m.%Y}",
        "shift": handover.shift_label,
        "banks": [
            {
                "name": row.bank,
                "pms": amount(row.pms),
                "pms_mark": cells.get(f"pms_mark.{row.bank}", ""),
                "terminal": money_text(row.terminal),
            }
            for row in numbers.banks
        ],
        "opera_term": opera["term"],
        "opera_taken": opera["taken"],
        "fiscal_cash_line": handover.blank.fiscal_cash_line,
        "refund_card": tg(numbers.refund_card),
        "other": tg(numbers.other),
        "refund_cash": tg(numbers.refund_cash),
        "x_cash": tg(numbers.x_cash),
        "note": revision.note,
        "values": values,
        "cells": cells | {"count_total": _counted(numbers.count_total)},
        "checks": payload["checks"],
        "count": _count_columns(handover.blank.denominations),
        "signatures": _signatures(
            {"out": revision.signers_out, "in": revision.signers_in},
            handover_signatures.sign_marks(handover, zone),
        ),
        "remarks": handover_signatures.remarks(handover),
        "footer": " · ".join(
            [
                f"Редакция {revision.number}",
                f"код {code}" if code else "черновик",
                f"напечатано {stamp(now, zone)}",
            ]
        ),
    }


def empty_sheet(
    config: ShiftHandoverConfig, kind: handover_api.SheetKind, zone: ZoneInfo, now: datetime
) -> dict[str, Any]:
    """«Пустой бланк» — запас на обрыв сети: его заполняют рукой, поэтому клетки пусты."""
    lines = ("",) * handover_api.SIGNERS_PER_SIDE
    return {
        "mismatch": kind is handover_api.SheetKind.MISMATCH,
        "plates": [],
        "banks": [{"name": bank} for bank in config.banks],
        "opera_term": handover_pms.TERM,
        "fiscal_cash_line": config.fiscal_cash_line,
        "values": {},
        "cells": {},
        "checks": {},
        "count": _count_columns(config.denominations),
        "signatures": _signatures({"out": lines, "in": lines}, {}),
        "footer": f"Пустой бланк · напечатано {stamp(now, zone)}",
    }


def _field_rows(
    before: handover_api.RevisionRead, after: handover_api.RevisionRead
) -> list[tuple[str, str]]:
    """Имя поля → строка бланка, в порядке бланка; банки и номиналы — обеих редакций."""
    banks = list(dict.fromkeys(row.bank for rev in (before, after) for row in rev.numbers.banks))
    notes = sorted({cell.note for rev in (before, after) for cell in rev.numbers.count})
    return [
        *((f"pms.{bank}", f"Опера — {bank}") for bank in banks),
        *((f"terminal.{bank}", f"X-отчёт терминала — {bank}") for bank in banks),
        ("refund_card", "Возврат по карте"),
        ("other", "Другое — с примечанием"),
        ("x_cash", "X-отчёт наличка"),
        ("refund_cash", "Возврат наличными"),
        *((f"count.{note}", f"Купюр по {whole(note)}") for note in reversed(notes)),
        ("coins", "Монеты"),
    ]


def _value(value: Decimal | int | None) -> str:
    if isinstance(value, int):
        return f"{value} шт."
    return tg(value) or "—"


def _people(names: tuple[str, ...]) -> str:
    return ", ".join(name for name in names if name) or "—"


def _changes(
    before: handover_api.RevisionRead, after: handover_api.RevisionRead
) -> list[dict[str, Any]]:
    """Что исправлено: только изменившиеся строки бланка, затем изменившиеся итоги."""
    rows = [("Вид бланка", _KIND_LABELS[before.kind], _KIND_LABELS[after.kind])]
    rows += [
        (label, _value(before.values.get(name)), _value(after.values.get(name)))
        for name, label in _field_rows(before, after)
    ]
    rows.append(("Примечание", before.note or "—", after.note or "—"))
    rows.append(("Смену сдал", _people(before.signers_out), _people(after.signers_out)))
    rows.append(("Смену принял", _people(before.signers_in), _people(after.signers_in)))
    old, new = before.numbers, after.numbers
    totals = (
        ("Итого Опера", old.pms_total, new.pms_total),
        ("Итого терминалы", old.terminal_total, new.terminal_total),
        ("Разница (Опера − X-отчёт)", old.difference, new.difference),
        ("Итого безналичные", old.card_total, new.card_total),
        ("Наличные (пересчёт)", old.count_total, new.count_total),
        ("X-отчёт наличка с возвратом", old.cash_with_refund, new.cash_with_refund),
    )
    changed = [
        {"label": label, "before": was, "after": became, "total": False}
        for label, was, became in rows
        if was != became
    ]
    return changed + [
        {"label": label, "before": _value(was), "after": _value(became), "total": True}
        for label, was, became in totals
        if was != became
    ]


def _check_rows(
    before: handover_api.HandoverRead, after: handover_api.HandoverRead
) -> list[dict[str, str]]:
    was, became = (handover_cash.cells_payload(read)["checks"] for read in (before, after))
    none = "проверки нет"
    return [
        {
            "label": label,
            "before": was[key]["text"] if was[key] else none,
            "after": became[key]["text"] if became[key] else none,
        }
        for key, label in (("card", "По карте"), ("cash", "По наличным"))
    ]


def correction_sheet(
    printed: handover_api.HandoverPrint,
    names: Mapping[uuid.UUID, str],
    zone: ZoneInfo,
    now: datetime,
) -> dict[str, Any]:
    """Лист «Исправление к передаче»: подписанный бланк остаётся, лист называет, что в нём
    стало другим, почему и кто это подтвердил."""
    handover, before = printed.handover, printed.corrects
    assert before is not None and printed.corrected_at is not None
    assert printed.corrected_by_user_id is not None
    after = handover.revision
    code = (after.content_sha256 or "")[:8]
    footer = [f"Редакция {after.number}", f"код {code}" if code else "черновик"]
    return {
        "plates": _plates(draft=after.frozen_at is None, trial=handover.trial),
        "date": f"{handover.shift_date:%d.%m.%Y}",
        "shift": handover.shift_label,
        "before": f"Редакция {before.number} · код {(before.content_sha256 or '')[:8]}",
        "after": " · ".join(footer),
        "reason": after.correction_reason or "",
        "changes": _changes(before, after),
        "checks": _check_rows(handover.model_copy(update={"revision": before}), handover),
        "author": names.get(printed.corrected_by_user_id, "Бывший сотрудник"),
        "author_mark": f"подтвердил(а) в программе {stamp(printed.corrected_at, zone)}",
        "signed_number": printed.printable[0],
        "footer": " · ".join([*footer, f"напечатано {stamp(now, zone)}"]),
    }


def tails_sheet(
    board: handover_api.TailBoard, *, trial: bool, zone: ZoneInfo, now: datetime
) -> dict[str, Any]:
    """«Лист хвостов»: открытые хвосты по номерам — запас на обрыв сети."""
    tails = sorted(board.open, key=lambda tail: (tail.rooms.casefold().zfill(8), tail.created_at))
    return {
        "plates": _plates(draft=False, trial=trial),
        "moment": stamp(now, zone),
        "rows": [
            {
                "rooms": tail.rooms,
                "kind": TAIL_LABELS[tail.kind],
                "money": money(tail.amount, tail.currency),
                "text": tail.text if tail.text is not None else "текст стёрт",
                "departed": tail.departed_open,
                "created": tail.created_at.astimezone(zone).strftime("%d.%m %H:%M"),
            }
            for tail in tails
        ],
        "totals": " · ".join(money(total.amount, total.currency) for total in board.totals),
        "footer": f"Лист хвостов · открытых: {len(tails)} · напечатано {stamp(now, zone)}",
    }
