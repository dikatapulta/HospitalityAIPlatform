"""Порядки трёх записок банкета (spec 0117 §3–§4, §6, §9; #1897): когда банкеты действуют и что
собирает отправка — шаги порядка, расчёт по действующему стандарту и цепочка исполнения.

Банкетная записка — о заработке приглашённых, правила у неё те же, что у выплаты
(`payout_route.py`): маршрут — только шаги порядка, заголовок из него, «На ознакомление» и модели
нет. Своего черновика в общей форме у неё нет: три записки заводит форма мероприятия
(`banquets.py`), автор правит только текст. Что запись — банкетная, она помнит сама
(`MemoForm.kind`).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from hospitality.modules.memos.access import invalid_input, not_found
from hospitality.modules.memos.banquet_schemas import (
    BanquetRecord,
    BanquetRules,
    SupplyRules,
    calculate,
)
from hospitality.modules.memos.banquet_standards import active_standards
from hospitality.modules.memos.banquet_store import banquet_event, linked_banquet
from hospitality.modules.memos.codec import memo_form, memo_title, seal_memo
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.payment_route import chain_records, route_stops
from hospitality.platform.memo_routes_config import (
    BANQUET_KINDS,
    MemoRoute,
    MemoRouteKind,
    PaymentMethod,
)
from hospitality.shared.db import session_scope

if TYPE_CHECKING:
    from datetime import date

    from hospitality.modules.memos.banquet_models import MemoBanquet
    from hospitality.modules.memos.route import Stop
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext


def is_banquet(memo: Memo) -> bool:
    form = memo_form(memo)
    return form is not None and form.kind in BANQUET_KINDS


def banquet_routes(config: TenantConfig) -> dict[MemoRouteKind, MemoRoute] | None:
    """Порядки трёх записок по видам, если банкеты у отеля действуют: флаг выплат, все три порядка
    и три цепочки исполнения — официантам и поварам платят выплатой, снабжению — по способу. Нет
    чего-то — None: записку мероприятия некому было бы подписать или исполнить."""
    chains = config.memo_execution_chains
    if not (
        config.memo_payout_routes_enabled and all((chains.payroll, chains.cash, chains.invoice))
    ):
        return None
    routes: dict[MemoRouteKind, MemoRoute] = {
        route.kind: route for route in config.memo_routes if route.kind in BANQUET_KINDS
    }
    return routes if len(routes) == len(BANQUET_KINDS) else None


def runs_banquets(config: TenantConfig, user_id: uuid.UUID) -> bool:
    """Ведёт ли он банкеты: заводит мероприятие и отправляет его записки."""
    return banquet_routes(config) is not None and user_id in config.memo_banquets.author_ids


def banquet_people(config: TenantConfig) -> set[uuid.UUID]:
    """Люди банкетных порядков: кто ведёт банкеты, кто утверждает стандарт и подписанты трёх
    записок. Бухгалтерии среди них нет — её шаги общие с остальными записками."""
    approver = config.memo_banquets.standard_approver_id
    people = set(config.memo_banquets.author_ids) | ({approver} if approver else set())
    for route in config.memo_routes:
        if route.kind in BANQUET_KINDS:
            people |= {user_id for step in route.steps for user_id in step.people_ids}
    return people


def banquet_key(config: TenantConfig, key: str | None) -> bool:
    """Ключ порядка банкетной записки этого отеля — действует порядок сейчас или нет."""
    return any(route.key == key for route in config.memo_routes if route.kind in BANQUET_KINDS)


def banquet_memo_title(route: MemoRoute, day: date) -> str:
    """Заголовок — из порядка, с датой: записок у банкета три, и без неё их в списке не различить.
    Названия мероприятия в нём нет — там бывает фамилия заказчика (§9)."""
    return f"{route.title} · {day:%d.%m.%Y}"


def standard_problem(banquet: MemoBanquet, rules: BanquetRules | None) -> str | None:
    """Почему по стандарту не посчитать: не утверждён или доля теперь от другой суммы."""
    if rules is None:
        return "standard_required"
    if isinstance(rules, SupplyRules) and rules.base.value != banquet.amount_base:
        return "base_changed"
    return None


async def plan_banquet(
    staff: StaffContext, memo: Memo, config: TenantConfig
) -> tuple[list[Stop], MemoForm]:
    """Отправка: шаги порядка, расчёт по действующей версии стандарта и снимок цепочки. Порядки
    убрали или автор банкеты больше не ведёт — `route_not_configured`; стандарта нет или он считает
    от другого — `standard_problem`; остальные отказы — `payment_route.route_stops`."""
    form, routes = memo_form(memo), banquet_routes(config)
    assert form is not None  # `is_banquet`
    if routes is None or staff.user_id not in config.memo_banquets.author_ids:
        raise invalid_input("route", "route_not_configured")
    route = routes[form.kind]
    async with session_scope() as session:
        found = await linked_banquet(session, memo.id)
        standard = (await active_standards(session)).get(form.kind)
        if found is None:  # связь уходит только вместе с запиской
            raise not_found()
        event = banquet_event(found, config.tzinfo)
        rules = standard.rules if standard is not None else None
        problem = standard_problem(found, rules)
        if problem is not None or standard is None or rules is None:
            raise invalid_input("standard", problem or "standard_required")
        supply = form.kind is MemoRouteKind.BANQUET_SUPPLY
        method = PaymentMethod(found.supply_method) if supply else None
        record = BanquetRecord(
            event=event,
            amount=found.amount if supply else None,
            standard=standard.version,
            calc=calculate(rules, found.guests, found.amount),
        )
    title = banquet_memo_title(route, event.day)
    if memo_title(memo) != title:  # менеджер мог поправить заголовок, пока черновик лежал
        memo.title_ciphertext = seal_memo(memo, "title_ciphertext", title)
    stops, titles = await route_stops(staff, route)
    if not stops:
        raise invalid_input("route", "author_only")
    chain = chain_records(config.memo_execution_chains.of(method))
    return sorted(stops), MemoForm(
        kind=form.kind, method=method, steps=titles, chain=chain, banquet=record
    )
