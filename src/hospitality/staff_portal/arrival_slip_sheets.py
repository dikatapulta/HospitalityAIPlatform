"""Листки по брони к печати (spec 0101 §5): номер брони целиком и QR ссылки заезда.

Комнаты и кода на листке нет. Токен виден один раз, поэтому листки показывает сразу ответ
на нажатие кнопки печати, как код заселения. Раскладка на бумаге — `static/checkin.css`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any, Final

from hospitality.modules.prearrival import api as prearrival_api
from hospitality.staff_portal import checkin

# Листков на странице A4: три в ряд, четыре ряда — QR того же размера, что на листке из
# карточки (28 мм), и поле под линию отреза.
SLIPS_PER_SHEET: Final = 12


async def sheets_context(
    slips: Sequence[prearrival_api.ArrivalSlip], *, tenant_slug: str
) -> dict[str, Any]:
    """Листки страницами, в порядке `slips`. QR рисуются в потоке: пачка на 150 заездов —
    около половины секунды счёта, и цикл событий на это время не должен стоять."""
    cards = await asyncio.to_thread(_cards, slips, tenant_slug)
    return {
        "count": len(cards),
        "sheets": [
            cards[start : start + SLIPS_PER_SHEET]
            for start in range(0, len(cards), SLIPS_PER_SHEET)
        ],
    }


def _cards(slips: Sequence[prearrival_api.ArrivalSlip], tenant_slug: str) -> list[dict[str, str]]:
    return [
        {
            "booking_ref": slip.booking_ref,
            "qr_svg": checkin.qr_svg(checkin.bind_link_url(tenant_slug, slip.token)),
        }
        for slip in slips
    ]
