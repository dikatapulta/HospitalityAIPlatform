"""Записка о выплате в черновике (spec 0117 §4, §9; #1894): порядки, которые подаёт вошедший, —
строками списка «Шаблон» рядом с шаблонами отеля. Чужих порядков он не видит.

Заголовок — из порядка, получателей, «На ознакомление», «Денежной записки» и «Оформить» у такой
записки нет — прячет их `static/memo_payout.js`, не пускает модуль. Порядок убрали или автора из
него вывели, а черновик остался — строка остаётся выбранной с объяснением: «Свободная форма» на
её месте открыла бы тексту о заработке и ознакомление, и модель.
"""

from __future__ import annotations

from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import memos_execution_texts as etexts


def draft_block(
    staff: StaffContext, config: TenantConfig, card: memos_api.MemoCard | None
) -> dict[str, Any] | None:
    """Порядки вошедшего с шагами словами; подавать нечего и черновик не о выплате — None."""
    payroll = [step.title for step in config.memo_execution_chains.payroll]
    options = [
        {
            "key": route.key,
            "title": route.title,
            "body": route.body,
            "payout": True,
            "route": etexts.PAYOUT_ROUTE.format(
                steps=etexts.PAY_ARROW.join([*(step.title for step in route.steps), *payroll])
            ),
        }
        for route in memos_api.payout_routes(config, staff.user_id)
    ]
    keys = {option["key"] for option in options}
    if card is not None and card.payout and card.template_key not in keys:
        options.append(
            {
                "key": card.template_key,
                "title": card.title,
                "body": "",
                "payout": True,
                "route": etexts.PAYOUT_GONE,
            }
        )
    if not options:
        return None
    return {
        "options": options,
        "hint": etexts.PAYOUT_HINT,
        "title_hint": etexts.PAYOUT_TITLE_HINT,
        "no_card": etexts.PAYOUT_NO_CARD,
    }
