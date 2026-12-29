"""Предупреждения о бюджете (spec 0093 §5): порог «израсходовано» и закупка сверх лимита.

Порог записывает само событие, меняющее числа (отправка закупки, строка лимита, перенос), — в
своей транзакции и под блокировкой подразделения: `record_crossed`. Уникальность «подразделение,
период, порог» держит одно предупреждение на порог за период, а блокировка — чтобы два события
разом не прошли порог незамеченными.

Зовёт людей рассылка воркера (`staff_portal/budgets_push.py`): `pushes_due` — кого и о чём,
`mark_pushed` — позвали. Сеть вне транзакции события (ADR-016), сбой службы пуша отправку
закупки не отменяет. Порог слышат распорядители подразделения и контролёры; о закупке сверх
лимита, пока она на подписи, — контролёры, кроме её автора. В тексте ни сумм, ни названий:
уведомление видно на заблокированном экране (spec 0050 §5).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.models import (
    BudgetAlert,
    DepartmentOwner,
    Purchase,
    PurchaseState,
)
from hospitality.modules.budgets.numbers import compute_numbers
from hospitality.modules.budgets.periods import budget_scope, hotel_config, hotel_today
from hospitality.modules.budgets.schemas import BudgetNumbers
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_budget_access import hotel_controller_ids
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

PUSH_NEAR_END: Final = "Бюджет подразделения подходит к концу"
PUSH_EXHAUSTED: Final = "Лимит подразделения исчерпан"
PUSH_OVERRUN: Final = "Закупка сверх лимита ждёт решения"
# Порог старше суток не зовёт: раздел выключали или рассылка стояла — числа уже другие.
PUSH_WINDOW: Final = timedelta(days=1)


@dataclass(frozen=True)
class BudgetPush:
    """Одно уведомление: текст, кого звать и что отметить после. `purchase_id` — закупка сверх
    лимита, иначе пороги подразделения `department_id`."""

    department_id: uuid.UUID
    body: str
    user_ids: frozenset[uuid.UUID]
    alert_ids: tuple[uuid.UUID, ...] = ()
    purchase_id: uuid.UUID | None = None


def crossed(numbers: BudgetNumbers, thresholds: Sequence[int]) -> list[int]:
    """Пороги, которые «израсходовано» прошло. Лимит задавали, но сняли или перенесли до нуля,
    а деньги уже заняты, — пройдены все; лимита не было вовсе — ни одного."""
    if numbers.spent_percent is None:
        spent = numbers.committed + numbers.paid
        return list(thresholds) if numbers.limit_set and spent > 0 else []
    return [threshold for threshold in thresholds if threshold <= numbers.spent_percent]


async def record_crossed(
    session: AsyncSession, department_ids: Collection[uuid.UUID], config: TenantConfig
) -> None:
    """Записать впервые пройденные пороги. Строки подразделений держит вызывающий."""
    scope = budget_scope(hotel_today(config), config.budgets)
    numbers = await compute_numbers(session, department_ids, scope)
    now = utc_now()
    rows = [
        {
            "id": uuid.uuid4(),
            "tenant_id": current_tenant_id(),
            "department_id": row.department_id,
            "period_start": scope.current,
            "threshold": threshold,
            "created_at": now,
        }
        for row in numbers.values()
        for threshold in crossed(row, config.budgets.alert_thresholds)
    ]
    if not rows:
        return
    added = await session.execute(
        insert(BudgetAlert)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["department_id", "period_start", "threshold"])
        .returning(BudgetAlert.department_id, BudgetAlert.threshold)
    )
    for department_id, threshold in added:
        logger.info(
            "budgets.threshold_crossed", department_id=str(department_id), threshold=threshold
        )


async def pushes_due() -> list[BudgetPush]:
    """О чём ещё не звали (под `tenant_context` вызывающего). Раздел выключен или конфиг отеля
    не читается — пусто: рассылка спрашивает каждый отель на каждом проходе."""
    tenant_id = current_tenant_id()
    try:
        config = await hotel_config(tenant_id)
    except AppError:
        return []
    if not config.budgets_enabled:
        return []
    async with session_scope() as session:
        alerts = (
            await session.scalars(
                select(BudgetAlert)
                .where(
                    BudgetAlert.pushed_at.is_(None),
                    BudgetAlert.created_at > utc_now() - PUSH_WINDOW,
                )
                .order_by(BudgetAlert.created_at, BudgetAlert.threshold)
            )
        ).all()
        overruns = (
            await session.execute(
                select(Purchase.id, Purchase.department_id, Purchase.author_id)
                .where(
                    Purchase.state == PurchaseState.PENDING,
                    Purchase.over_limit_by.is_not(None),
                    Purchase.overrun_pushed_at.is_(None),
                )
                .order_by(Purchase.sent_at)
            )
        ).all()
        if not alerts and not overruns:
            return []
        owners: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
        for department_id, user_id in await session.execute(
            select(DepartmentOwner.department_id, DepartmentOwner.user_id).where(
                DepartmentOwner.department_id.in_({alert.department_id for alert in alerts})
            )
        ):
            owners[department_id].add(user_id)
    controllers = await hotel_controller_ids(tenant_id)
    return [
        *_alert_pushes(alerts, owners, controllers),
        *(
            BudgetPush(
                department_id=department_id,
                body=PUSH_OVERRUN,
                user_ids=controllers - {author_id},
                purchase_id=purchase_id,
            )
            for purchase_id, department_id, author_id in overruns
        ),
    ]


def _alert_pushes(
    alerts: Sequence[BudgetAlert],
    owners: dict[uuid.UUID, set[uuid.UUID]],
    controllers: frozenset[uuid.UUID],
) -> list[BudgetPush]:
    """Одно уведомление на подразделение: одна закупка прошла и 80, и 100 % — зовёт старший."""
    by_department: dict[uuid.UUID, list[BudgetAlert]] = defaultdict(list)
    for alert in alerts:
        by_department[alert.department_id].append(alert)
    return [
        BudgetPush(
            department_id=department_id,
            body=PUSH_EXHAUSTED if any(row.threshold >= 100 for row in rows) else PUSH_NEAR_END,
            user_ids=controllers | owners.get(department_id, set()),
            alert_ids=tuple(row.id for row in rows),
        )
        for department_id, rows in by_department.items()
    ]


async def mark_pushed(pushes: Sequence[BudgetPush]) -> None:
    """Отметить: позвали или звать некого."""
    alert_ids = [alert_id for push in pushes for alert_id in push.alert_ids]
    purchase_ids = [push.purchase_id for push in pushes if push.purchase_id is not None]
    if not alert_ids and not purchase_ids:
        return
    now = utc_now()
    async with session_scope() as session:
        await session.execute(
            update(BudgetAlert).where(BudgetAlert.id.in_(alert_ids)).values(pushed_at=now)
        )
        # `updated_at` закупки не трогаем: её поля и состояние не менялись.
        await session.execute(
            update(Purchase)
            .where(Purchase.id.in_(purchase_ids))
            .values(overrun_pushed_at=now, updated_at=Purchase.updated_at)
        )
