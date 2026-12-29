"""«Подтянуть из Opera»: суммы отчёта оплат — в колонку «Опера» черновика (spec 0103 §7).

Отчёт оплат за бизнес-дату приходит через порт PMS (`PmsPaymentTotals`: код оплаты → сумма).
Сумма банка — сумма его кодов из `shift_handover.pms_payment_codes`; у банка, на который код
указывает, но кода в отчёте нет, — 0,00: оплат по нему за день не было. Банк без единого кода
и коды без банка (наличные, city ledger) в колонку не идут: первый вписывают руками, вторых
на бланке нет. Строка из отчёта — `origin = pms_report`; правка человека после — `manual`,
на экране «изменено вручную».

Повтор заменяет суммы новым отчётом, строк не удваивает (upsert по ключу строки). Черновик
становится видом «Не сходится», редакция запоминает бизнес-дату и время снимка, и с этого
момента вид бланка ставит сервер при фиксации (`pms_kind.py`, ADR-034 §3).

Опрос порта — до замка передачи: адаптер читает свою таблицу своей сессией. В логах — id,
номер редакции, число банков и кодов без банка; сумм нет.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from sqlalchemy.dialects.postgresql import insert

from hospitality.modules.shift_handover.access import load_desk
from hospitality.modules.shift_handover.errors import pms_unavailable
from hospitality.modules.shift_handover.models import (
    HandoverLine,
    LineOrigin,
    LineSource,
    SheetKind,
)
from hospitality.modules.shift_handover.schemas import HandoverRead
from hospitality.modules.shift_handover.service import editable_draft
from hospitality.modules.shift_handover.store import locked, read_in_session
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_shift_handover
from hospitality.shared.ports.pms import PmsPaymentTotals, get_pms
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

_ZERO: Final = Decimal("0.00")


def bank_sums(
    totals: PmsPaymentTotals, codes: Mapping[str, str], banks: tuple[str, ...]
) -> tuple[dict[str, Decimal], int]:
    """Сумма Opera по каждому банку бланка, у которого есть код, и число кодов отчёта без банка."""
    mapped = set(codes.values())
    sums = {bank: _ZERO for bank in banks if bank in mapped}
    unmapped = 0
    for row in totals.rows:
        bank = codes.get(row.payment_code)
        if bank is None or bank not in sums:
            unmapped += 1
            continue
        sums[bank] += row.amount
    return sums, unmapped


async def pull_from_pms(staff: StaffContext, handover_id: uuid.UUID) -> HandoverRead:
    """Заполнить колонку «Опера» черновика из отчёта оплат. Соответствия кодов у отеля нет
    или отчёта ещё не было — ERR-HANDOVER-006; черновика нет — ERR-HANDOVER-002; исправление
    закрытой тянет не старший — ERR-HANDOVER-005."""
    desk = await load_desk(staff)
    codes = desk.config.pms_payment_codes
    if not codes:
        raise pms_unavailable("not_configured")
    totals = await get_pms().fetch_payment_totals(current_tenant_id())
    if totals is None:
        raise pms_unavailable("no_report")
    sums, unmapped = bank_sums(totals, codes, desk.config.banks)
    async with session_scope() as session:
        handover = await locked(session, handover_id)
        revision = await editable_draft(session, desk, handover)
        now = utc_now()
        for bank, amount in sums.items():
            await session.execute(
                insert(HandoverLine)
                .values(
                    id=uuid.uuid4(),
                    tenant_id=current_tenant_id(),
                    revision_id=revision.id,
                    source=LineSource.PMS,
                    key=bank,
                    amount=amount,
                    quantity=None,
                    currency=desk.config.currency,
                    origin=LineOrigin.PMS_REPORT,
                    updated_by_user_id=staff.user_id,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    constraint="uq_handover_lines_revision_id_source_key",
                    set_={
                        "amount": amount,
                        "quantity": None,
                        "origin": LineOrigin.PMS_REPORT.value,
                        "updated_by_user_id": staff.user_id,
                        "updated_at": now,
                    },
                )
            )
        revision.kind = SheetKind.MISMATCH
        revision.pms_business_date = totals.business_date
        revision.pms_taken_at = totals.taken_at
        revision.updated_at = now
        result = await read_in_session(session, desk, handover)
    record_shift_handover("pulled_from_pms")
    logger.info(
        "shift_handover.pulled_from_pms",
        handover_id=str(handover_id),
        revision=result.revision.number,
        banks=len(sums),
        unmapped_codes=unmapped,
        actor_user_id=str(staff.user_id),
    )
    return result
