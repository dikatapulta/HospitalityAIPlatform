"""Лист счётчиков отеля за месяц для ведомости подписки (spec 0097 §2.1).

Каждое число считает владелец своих данных, лист их только складывает (канон сводки дня,
spec 0035 §6, P-5): проживания — `guests`, диалоги — `channels/common`, заявки — `requests`,
учётки — `platform`, расход на модель — `ai/gateway`. Склейка живёт в `tools/`: доменный
модуль `billing` не видит `ai/` и `channels/` (FOUNDATION §5.1). Панель оператора (#1194)
возьмёт сборщик себе.

Вызывается внутри `tenant_context` отеля; окно — месяц отеля от `billing_api.month_window`.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import get_args

from hospitality.ai.gateway import api as gateway_api
from hospitality.channels.common.dialogue_count import count_guest_dialogues
from hospitality.modules.billing import api as billing_api
from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.staff_logins import count_active_staff_accounts
from hospitality.shared.tenancy import current_tenant_id


async def collect_usage(month: date) -> billing_api.UsageCounts:
    """Счётчики текущего отеля за месяц `month` (первое число) — без записи."""
    window = await billing_api.month_window(month)
    start, end = window.start, window.end
    requests = await requests_api.period_summary(month, _last_day(month))
    return billing_api.UsageCounts(
        period_start=start,
        period_end=end,
        stays=await guests_api.count_stays_checked_in_between(start, end),
        guest_dialogues=await count_guest_dialogues(created_after=start, created_before=end),
        requests=requests.total.created,
        staff_accounts=await count_active_staff_accounts(current_tenant_id()),
        llm_usd_by_purpose={
            purpose: await gateway_api.spend_usd_between(
                created_after=start, created_before=end, purpose=purpose
            )
            for purpose in get_args(gateway_api.LlmPurpose)
        },
    )


def _last_day(month: date) -> date:
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
