"""«Подтянуть из Opera» на экране «Касса» (spec 0103 §7, #1566): кнопка, подпись колонки, пометки.

Суммы подтягивает модуль `shift_handover` (`pull_from_pms`), здесь — только вид. Кнопка есть
у черновика, когда отель задал соответствие кодов оплаты Opera банкам
(`TenantConfig.shift_handover.pms_payment_codes`). У подтянутой редакции под колонкой «Опера» —
бизнес-дата отчёта и «из Opera {время}», у банка, чью сумму человек вписал сам, —
«изменено вручную» (ячейка `pms_mark.<банк>`: её ставит и ответ на правку поля), а выбора вида
бланка нет — его поставит фиксация.
"""

from __future__ import annotations

from typing import Any, Final
from zoneinfo import ZoneInfo

from hospitality.modules.shift_handover import api as handover_api

TERM: Final = "Opera — за бизнес-дату"
EDITED: Final = "изменено вручную"


def mark_cells(revision: handover_api.RevisionRead, banks: tuple[str, ...]) -> dict[str, str]:
    """Пометка у суммы Opera каждого банка: вписанная человеком на подтянутой редакции —
    «изменено вручную»; из отчёта или пустая — без пометки."""
    if revision.pms_taken_at is None:
        return {}
    from_report = set(revision.pms_report_fields)
    cells = {}
    for bank in banks:
        name = f"pms.{bank}"
        edited = name in revision.values and name not in from_report
        cells[f"pms_mark.{bank}"] = EDITED if edited else ""
    return cells


def view(handover: handover_api.HandoverRead, zone: ZoneInfo, *, edit: bool) -> dict[str, Any]:
    """Контекст `_handover_pms.html`: кнопка, подтянута ли редакция, подписи под колонкой."""
    revision = handover.revision
    taken_at, business_date = revision.pms_taken_at, revision.pms_business_date
    pulled = taken_at is not None
    term = TERM
    if business_date is not None:
        term = f"{TERM} {business_date:%d.%m.%Y}"
    return {
        "button": edit and handover.pms_payments,
        "pulled": pulled,
        "term": term,
        "taken": (
            f"из Opera {taken_at.astimezone(zone):%H:%M %d.%m.%Y}" if taken_at is not None else ""
        ),
    }
