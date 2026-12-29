"""Пуш о сроке задачи «Продаж» (spec 0098 §8, #1514) — канон `staff_push`, шаг прохода
рассылки (`push_sweep.py`): те же подписанные сотрудники отеля и та же отправка на все телефоны.

Кого звать и что сказать, решает модуль (`sales_api.tasks_to_push`): исполнитель и его
заместители, задача руководителю — всем с `assign` в отделе. Текст — надпись правила и номер
запроса, без имён, текста задачи и сумм: уведомление видно на заблокированном экране.
Нажатие ведёт в «Мои дела». Отметка «позвали» — когда дошло хоть на один телефон или звать
некого (никто из адресатов не подписан); все отправки не дошли — повтор следующим проходом.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from hospitality.modules.sales import api as sales_api
from hospitality.platform.staff_push import PushMessage, StaffPushSubscription
from hospitality.platform.staff_push_journal import PushRecipient
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

type Deliver = Callable[[list[StaffPushSubscription], PushMessage], Awaitable[bool]]


async def announce_sales_tasks(
    recipients: Sequence[PushRecipient], tenant_slug: str, deliver: Deliver
) -> int:
    """Позвать о наступивших сроках задач отеля (под `tenant_context` вызывающего); вернуть,
    о скольких задачах позвали."""
    pushes = await sales_api.tasks_to_push()
    if not pushes:
        return 0
    by_user = {recipient.user_id: recipient for recipient in recipients}
    url = f"/staff/{tenant_slug}/sales/tasks"
    done = []
    for push in pushes:
        message = PushMessage(
            title=sales_api.TASK_PUSH_TITLE,
            body=push.body,
            url=url,
            tag=f"sales-task-{push.task_id}",
        )
        targets = [by_user[user_id] for user_id in push.user_ids if user_id in by_user]
        results = [await deliver(list(target.subscriptions), message) for target in targets]
        if not targets or any(results):
            done.append(push.task_id)
    await sales_api.mark_tasks_pushed(done)
    logger.info("sales.task_pushes_sent", due=len(pushes), announced=len(done))
    return len(done)
