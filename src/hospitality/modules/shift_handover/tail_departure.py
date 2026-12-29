"""Выезд гостя с открытым хвостом (spec 0103 §5, «Выезд»; P-6, P-8).

Подписчик `stay.checked_out` (регистрирует `hospitality/worker.py`): хвостам этого проживания
ставит `guest_left_at`. Связь с проживанием есть только у отеля с чтением Opera (`tails.py`),
поэтому без неё сигнала нет — контроль держит лист хвостов при передаче. Выезд не запрещается:
его проводит Opera. Хвост связан с проживанием, а не с номером: следующий гость номера хвоста
не наследует. Идемпотентность — естественный ключ эффекта: отметку ставит только пустой
`guest_left_at`, повтор доставки строк не находит.
"""

from __future__ import annotations

from sqlalchemy import update

from hospitality.modules.guests import api as guests_api
from hospitality.modules.shift_handover.tail_models import ShiftTail
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_shift_tails_departed_open

logger = get_logger(module=__name__)


async def on_stay_checked_out(event: guests_api.StayCheckedOut) -> None:
    """Отметить выезд гостя у хвостов его проживания; открытые — в счётчик метрики."""
    async with session_scope() as session:
        marked = (
            await session.execute(
                update(ShiftTail)
                .where(ShiftTail.stay_id == event.stay_id, ShiftTail.guest_left_at.is_(None))
                .values(guest_left_at=utc_now())
                .returning(ShiftTail.id, ShiftTail.outcome)
                .execution_options(synchronize_session=False)
            )
        ).all()
    if not marked:
        return
    still_open = sum(1 for row in marked if row.outcome is None)
    if still_open:
        record_shift_tails_departed_open(still_open)
    logger.info(
        "shift_tail.guest_left",
        stay_id=str(event.stay_id),
        tails=len(marked),
        still_open=still_open,
    )
