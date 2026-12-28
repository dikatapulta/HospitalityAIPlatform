"""«Как платить» в черновике денежной записки (spec 0117 §4, #1883, PR 2б): способ и порядок
словами. Блок есть, когда порядок у отеля действует (`memos_api.payment_route`), и стоит под
отметкой «Денежная записка»; без способа записку не отправить (`method_required`).
"""

from __future__ import annotations

from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_routes_config import PaymentMethod
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal import memos_texts as texts


def draft_block(config: TenantConfig, card: memos_api.MemoCard | None) -> dict[str, Any] | None:
    """Способы с порядком каждого: шаги подписи, затем шаги бухгалтерии. Порядка нет — None."""
    route = memos_api.payment_route(config)
    if route is None:
        return None
    chosen = card.payment_method if card is not None else None
    signing = [step.title for step in route.steps]
    return {
        "title": etexts.PAY_TITLE,
        "hint": etexts.PAY_HINT,
        "pick": texts.MESSAGES["method_required"],
        "options": [
            {
                "value": method.value,
                "label": etexts.PAY_METHODS[method.value],
                "checked": method is chosen,
                "route": etexts.PAY_ROUTE.format(
                    steps=etexts.PAY_ARROW.join(
                        [
                            *signing,
                            *(step.title for step in config.memo_execution_chains.of(method)),
                        ]
                    )
                ),
            }
            for method in PaymentMethod
        ],
    }
