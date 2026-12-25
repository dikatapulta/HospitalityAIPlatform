"""Блок «Листки по броням» страницы «Заселение» (spec 0101 §5): что печатать и поиск брони.

Ночная смена печатает пачку на сегодня и прикладывает листок к регистрационной карте по
номеру брони; для брони, появившейся днём, — «Листок по брони». Сами листки —
`arrival_slip_sheets.py`, маршруты — `checkin_pages.py`, выпуск и поиск — `prearrival_api`;
здесь только контекст и тексты.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.shared.humanize import month_day_ru

EMPTY_BOOKING: Final = "Введите номер брони или его последние знаки."
BOOKING_NOT_FOUND: Final = (
    "Такой брони среди заездов нет. Проверьте номер; если гость уже заселён — "
    "откройте карточку его комнаты и печатайте листок оттуда."
)
CHOOSE_BOOKING: Final = "Номер совпал у нескольких броней — выберите нужную."
TOO_MANY_BOOKINGS: Final = (
    f"Показаны первые {prearrival_api.MAX_BOOKING_MATCHES} — введите больше знаков номера."
)
NOTHING_TO_PRINT: Final = "Новых листков на сегодня нет."


async def panel_context(
    *,
    booking: str = "",
    error: str | None = None,
    matches: Sequence[prearrival_api.ArrivalInviteRead] = (),
) -> dict[str, Any]:
    """Блок «Листки по броням»: сколько печатать сегодня, поле поиска, выбор брони."""
    return {
        "due": await prearrival_api.count_day_slips(),
        "nothing": NOTHING_TO_PRINT,
        "booking": booking,
        "error": error,
        "choose": CHOOSE_BOOKING if matches else None,
        "too_many": (
            TOO_MANY_BOOKINGS if len(matches) >= prearrival_api.MAX_BOOKING_MATCHES else None
        ),
        "matches": [
            {
                "invite_id": str(invite.id),
                "booking_ref": invite.booking_ref,
                "arrival": month_day_ru(invite.arrival_date),
            }
            for invite in matches
        ],
    }


async def entered_by_slip(stay: guests_api.StayRead) -> bool:
    """«Гость вошёл по листку брони» — для карточки; у проживания без брони — нет."""
    if stay.pms_booking_ref is None:
        return False
    return prearrival_api.LinkDelivery.PAPER in await prearrival_api.arrival_entries(stay.id)
