"""Файл ведомости для счёта (spec 0097 §2.5): CSV, который Excel открывает двойным щелчком.

Формат — копия канона `staff_portal/memos_archive_file.csv_bytes` (BOM, `;`, все ячейки в
кавычках, ячейка с `=`, `+`, `-`, `@` — с апострофом, чтобы не стать формулой): кабинет
доменный модуль импортировать не вправе (FOUNDATION §5.1). Три блока: шапка, строки с итогом,
счётчики, по которым посчитано.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from decimal import Decimal
from typing import Final

from hospitality.modules.billing.models import StatementMarkKind
from hospitality.modules.billing.schemas import StatementRead

_FORMULA_STARTS: Final = ("=", "+", "-", "@", "\t", "\r")


def statement_csv(statement: StatementRead, *, hotel_name: str) -> bytes:
    usage = statement.usage
    issued = statement.marked_at(StatementMarkKind.ISSUED)
    paid = statement.marked_at(StatementMarkKind.PAID)
    rows: list[Sequence[str]] = [
        ("Отель", hotel_name),
        ("Месяц", f"{statement.month:%Y-%m}"),
        ("Редакция", str(statement.revision)),
        ("Причина исправления", statement.reason or ""),
        ("Валюта", statement.currency),
        ("Выставлен", "" if issued is None else f"{issued:%Y-%m-%d}"),
        ("Оплачен", "" if paid is None else f"{paid:%Y-%m-%d}"),
        (),
        ("Позиция", "Количество", "Цена", "Сумма"),
        *(
            (line.label, _number(line.quantity), _number(line.unit_price), _number(line.amount))
            for line in statement.lines
        ),
        ("Итого", "", "", _number(statement.total)),
        (),
        ("Счётчики за месяц", "Значение"),
        ("Проживания", str(usage.stays)),
        ("Диалоги гостей", str(usage.guest_dialogues)),
        ("Заявки", str(usage.requests)),
        ("Учётки персонала", str(usage.staff_accounts)),
        ("Расход на модель, $", _number(usage.llm_usd)),
        *(
            (f"Расход на модель, $: {purpose}", _number(amount))
            for purpose, amount in sorted(usage.llm_usd_by_purpose.items())
        ),
        ("Включено в тариф, $", _number(statement.tariff.included_llm_usd)),
    ]
    return _csv_bytes(rows)


def _number(value: Decimal) -> str:
    """Число с запятой — как его ждёт Excel в русской локали."""
    return format(value, "f").replace(".", ",")


def _csv_bytes(rows: Sequence[Sequence[str]]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    for row in rows:
        writer.writerow([f"'{cell}" if cell.startswith(_FORMULA_STARTS) else cell for cell in row])
    return out.getvalue().encode("utf-8-sig")
