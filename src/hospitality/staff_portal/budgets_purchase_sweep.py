"""Страховка пары «закупка ↔ записка» (spec 0093 §4): проход воркера.

Закупку ведёт сама записка, в одной транзакции (`budgets_purchase_memo.follow_step`). Путь,
который её обошёл, — правка базы, действие старого образа при обновлении, удаление записки по
сроку — оставил бы сумму занятой навсегда. Проход сверяет незакрытые закупки отеля со статусами
их записок и доводит разошедшуюся: записка закрыта без одобрения — `released`, подписана всеми —
`approved` (одобренную освобождать нельзя: деньги обещаны), записки нет — `released`.

Сверка идёт в два взгляда: сначала без блокировок, затем каждая разошедшаяся — под блокировкой
записки и заново. Действие, начатое между взглядами, заканчивается само, и чинить уже нечего.
Расхождение — WARNING `budgets.purchase_out_of_sync` и метрика `budget_purchases_settled_total`.
Воркер — второй composition root; из кабинета он берёт этот модуль отдельной строкой контракта 7.
"""

from __future__ import annotations

import uuid

import structlog

from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import list_configured_tenant_ids
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_budget_purchase_settled
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.budgets_purchase_memo import memo_outcome

logger = get_logger(module=__name__)


async def settle_purchases() -> int:
    """Один проход по отелям; вернуть, сколько закупок пришлось довести. Сбой отеля — ERROR
    ERR-BUDGET-004, остальные отели идут."""
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        settled = 0
        for tenant_id in tenant_ids:
            try:
                with tenant_context(tenant_id):
                    settled += await _settle_tenant()
            except Exception:
                logger.error(
                    "budgets.pair_check_failed",
                    error_code=budgets_api.ERR_BUDGET_PAIR_CHECK_FAILED,
                    tenant_id=str(tenant_id),
                    exc_info=True,
                )
        return settled


async def _settle_tenant() -> int:
    async with session_scope() as session:
        opened = await budgets_api.open_purchases(session)
        if not opened:
            return 0
        memo_ids = [row.memo_id for row in opened if row.memo_id is not None]
        statuses = await memos_api.memo_statuses(session, memo_ids)
    settled = 0
    for memo_id, status in statuses.items():
        if memo_outcome(status) is not None:
            settled += await _settle_one(memo_id)
    if len(memo_ids) < len(opened):
        async with session_scope() as session:
            orphans = await budgets_api.release_orphans(session)
        for _ in range(orphans):
            record_budget_purchase_settled("memo_deleted")
        settled += orphans
    return settled


async def _settle_one(memo_id: uuid.UUID) -> bool:
    async with session_scope() as session:
        status = await memos_api.locked_memo_status(session, memo_id)
        outcome = memo_outcome(status) if status is not None else None
        if outcome is None or not await budgets_api.settle_purchase(session, memo_id, outcome):
            return False
    record_budget_purchase_settled(outcome.value)
    return True
