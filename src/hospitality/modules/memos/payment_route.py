"""Порядок денежной записки (spec 0117 §3–§4, ADR-038, #1883): этапы подписи, затем шаги
порядка — главный бухгалтер последним — и снимок цепочки исполнения.

Номер шага — 11, 12, … в `memo_signatures.stage`; этапы spec 0077 — 1…9, номера не пересекаются.
Дальше записка идёт по листу обычным ходом. Способ выбирает автор, цепочку по нему берёт код.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, Final

from hospitality.modules.memos.access import active_members, invalid_input
from hospitality.modules.memos.codec import memo_form
from hospitality.modules.memos.deposit import is_deposit
from hospitality.modules.memos.execution_schemas import (
    ExecutionStepRecord,
    MemoForm,
    RouteStepRecord,
)
from hospitality.modules.memos.models import Memo, MemoKind, MemoSignature, SignatureRole
from hospitality.modules.memos.route import Stop
from hospitality.platform.memo_config import PURCHASE_TEMPLATE_KEY
from hospitality.platform.memo_routes_config import ExecutionStep, MemoRoute, MemoRouteKind

if TYPE_CHECKING:
    import uuid

    from hospitality.modules.memos.schemas import MemoDraftInput
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext

# Номер первого шага порядка — следующий; этапы сотрудников меньше (`MAX_MEMO_STAGE` = 9).
ROUTE_STEP_BASE: Final = 10


def is_route_step(stage: int | None) -> bool:
    return stage is not None and stage > ROUTE_STEP_BASE


def stage_recipients(rows: Collection[MemoSignature]) -> list[uuid.UUID]:
    """Получатели этапов — выбор автора; людей порядка каждая отправка берёт из настройки."""
    return [
        row.user_id
        for row in rows
        if row.role is SignatureRole.SIGNER and not is_route_step(row.stage)
    ]


def payment_route(config: TenantConfig) -> MemoRoute | None:
    """Порядок денежной записки, если он действует: флаг, приём вложений (без него в черновике
    нет отметки «Денежная записка»), порядок и обе цепочки. Настроена одна — порядка нет: записка
    второго способа осталась бы без исполнителей."""
    chains = config.memo_execution_chains
    if not (config.memo_routes_enabled and config.memo_attachments_enabled):
        return None
    if not (chains.cash and chains.invoice):
        return None
    return next((r for r in config.memo_routes if r.kind is MemoRouteKind.PAYMENT), None)


def draft_form(config: TenantConfig, draft: MemoDraftInput) -> MemoForm | None:
    """Способ черновика. Не выбран — None: сохранить можно, отправить нельзя. У записки без
    отметки «Денежная записка» и у отеля без порядка способа нет (ERR-PLATFORM-002)."""
    if draft.payment_method is None:
        return None
    if payment_route(config) is None:
        raise invalid_input("payment_method", "route_not_configured")
    if not draft.monetary:
        raise invalid_input("payment_method", "not_monetary")
    return MemoForm(method=draft.payment_method)


def copied_form(config: TenantConfig, source: MemoForm | None) -> MemoForm | None:
    """«На основе»: переносится способ, шаги соберёт отправка; порядок у отеля сняли — ничего.
    Выплата остаётся выплатой и без порядка: её текст — о заработке коллег (spec 0117 §9)."""
    if source is not None and source.kind is MemoRouteKind.PAYOUT:
        return MemoForm(kind=MemoRouteKind.PAYOUT)
    if source is None or payment_route(config) is None:
        return None
    return MemoForm(method=source.method)


async def route_stops(
    staff: StaffContext, route: MemoRoute
) -> tuple[list[Stop], tuple[RouteStepRecord, ...]]:
    """Шаги порядка номерами 11, 12, … и их названия — у всех видов порядка одинаково: автор с
    шага выпадает (его отправка — уже подпись), пустой шаг пропускается, ушёл из отеля —
    `not_a_member`. Не осталось никого — пусто, отказ `author_only` — у вызывающего."""
    active = await active_members(staff.tenant_id)
    stops: list[Stop] = []
    titles: list[RouteStepRecord] = []
    for number, step in enumerate(route.steps, start=ROUTE_STEP_BASE + 1):
        people = [user_id for user_id in step.people_ids if user_id != staff.user_id]
        if any(user_id not in active for user_id in people):
            raise invalid_input("route", "not_a_member")
        if people:
            titles.append(RouteStepRecord(stage=number, title=step.title))
            stops += [Stop(stage=number, user_id=user_id) for user_id in people]
    return stops, tuple(titles)


def chain_records(steps: Iterable[ExecutionStep]) -> tuple[ExecutionStepRecord, ...]:
    """Снимок цепочки исполнения: без людей — их берёт настройка в день отметки."""
    return tuple(
        ExecutionStepRecord(key=step.key, title=step.title, document=step.document)
        for step in steps
    )


async def plan_payment(
    staff: StaffContext, memo: Memo, config: TenantConfig, stages: list[Stop]
) -> tuple[list[Stop], MemoForm | None]:
    """Отправка: к маршруту этапов — шаги порядка, к содержимому — снимок. Записка не денежная,
    «О закупке» бюджета (spec 0117 §10, PR 5) или порядок не действует — маршрут как был.

    Человек шага подписывает один раз — из этапов он выпадает. Без способа — `method_required`,
    чужих подписей не осталось — `author_only` (ERR-PLATFORM-002), остальное — `route_stops`."""
    route = payment_route(config)
    by_budget = config.budgets_enabled and memo.template_key == PURCHASE_TEMPLATE_KEY
    ordinary = memo.kind is MemoKind.MEMO and not is_deposit(memo) and not by_budget
    if route is None or not (ordinary and memo.monetary):
        return stages, None
    chosen = memo_form(memo)
    if chosen is None:
        raise invalid_input("payment_method", "method_required")
    steps, titles = await route_stops(staff, route)
    on_steps = {stop.user_id for stop in steps}
    plan = sorted([*(stop for stop in stages if stop.user_id not in on_steps), *steps])
    if not plan:
        raise invalid_input("route", "author_only")
    chain = chain_records(config.memo_execution_chains.of(chosen.method))
    return plan, MemoForm(method=chosen.method, steps=titles, chain=chain)
