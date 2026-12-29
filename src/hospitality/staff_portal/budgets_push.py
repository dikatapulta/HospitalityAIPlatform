"""Пуши «Бюджетов» (spec 0093 §5) — канон `sales_push.py`, шаг прохода рассылки
(`push_sweep.py`): те же подписанные сотрудники отеля и та же отправка на все телефоны.

Кого звать и что сказать, решает модуль (`budgets_api.pushes_due`): о пороге — распорядителей
подразделения и контролёров, о закупке сверх лимита — контролёров. Текст — без сумм и названий:
уведомление видно на заблокированном экране (spec 0050 §5). Нажатие ведёт на экран подразделения
или на «Закупки». Отметка «позвали» — когда дошло хоть на один телефон или звать некого (никто из
адресатов не подписан); все отправки не дошли — повтор следующим проходом.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Final

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.staff_push import PushMessage, StaffPushSubscription
from hospitality.platform.staff_push_journal import PushRecipient
from hospitality.shared.logging import get_logger
from hospitality.staff_portal.budgets import NAV_TITLE

logger = get_logger(module=__name__)

type Deliver = Callable[[list[StaffPushSubscription], PushMessage], Awaitable[bool]]

# Сутки: телефон, выключенный на ночь, получит уведомление утром (как у записок).
BUDGET_PUSH_TTL_SECONDS: Final = 86_400


def _message(push: budgets_api.BudgetPush, tenant_slug: str) -> PushMessage:
    base = f"/staff/{tenant_slug}/budgets"
    if push.purchase_id is not None:
        url, tag = f"{base}/purchases", f"budget-purchase-{push.purchase_id}"
    else:
        # Одна метка на подразделение: «исчерпан» заменяет прежнее «подходит к концу».
        url, tag = f"{base}/departments/{push.department_id}", f"budget-{push.department_id}"
    return PushMessage(title=NAV_TITLE, body=push.body, url=url, tag=tag)


async def announce_budgets(
    recipients: Sequence[PushRecipient], tenant_slug: str, deliver: Deliver
) -> int:
    """Позвать о порогах и превышениях отеля (под `tenant_context` вызывающего); вернуть,
    о скольких позвали."""
    pushes = await budgets_api.pushes_due()
    if not pushes:
        return 0
    by_user = {recipient.user_id: recipient for recipient in recipients}
    done = []
    for push in pushes:
        message = _message(push, tenant_slug)
        targets = [by_user[user_id] for user_id in push.user_ids if user_id in by_user]
        results = [await deliver(list(target.subscriptions), message) for target in targets]
        if not targets or any(results):
            done.append(push)
    await budgets_api.mark_pushed(done)
    logger.info("budgets.pushes_sent", due=len(pushes), announced=len(done))
    return len(done)
