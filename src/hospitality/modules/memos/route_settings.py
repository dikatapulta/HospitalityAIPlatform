"""Настройка порядков записок (spec 0117 §3, #1883, #1894): что вправе сохранить менеджер — порядок
денежной записки с двумя цепочками и порядки выплат с одной на всех, `payroll`. Порядки банкета —
`banquet_settings.py`, правила и запись (`save_routes`) — отсюда.

Настройка — данные отеля (`platform/memo_routes_config.py`), правка — `mutate_tenant_config` под
блокировкой строки тенанта. Люди на шагах читают записки и отмечают выдачу денег, поэтому:
- себя менеджер не добавляет — `not_self`: это делает другой менеджер или суперадмин. Поставленный
  другим остаётся, и правка соседнего шага ему не мешает; у своего шага исполнения способ и
  документ меняет и действующих коллег снимает тоже другой менеджер — `own_step`; он же добавляет,
  кто подаёт выплату или ведёт банкеты, в порядок, который менеджер подписывает: их записки
  открылись бы ему самому. Утверждать стандарт банкета он себя тоже не назначает.
  Подавать выплату сам менеджер может — свою записку он и так видит, а подписывают её другие;
- на шаге — только действующие сотрудники отеля, `not_a_member`;
- шаг исполнения, который ещё не отмечен хоть у одной незавершённой записки, не удаляется —
  `step_in_use`: он в её снимке, и без людей записка на нём встала бы;
- карточка сохраняется целиком, поэтому страница шлёт и ключи порядков и шагов исполнения, что
  были на ней (`seen`): у отеля за это время они стали другими — второй менеджер добавил или убрал
  порядок либо шаг — `stale`, и страница со старым списком чужую правку молча не сотрёт. Порядки
  банкета ключей на странице не держат: их три, по одному на вид, и убрать их нельзя.
Пароль того, кто сохраняет, спрашивает экран (как у «Возврата депозита», sec#44). В логах — число
шагов и кто; без названий и людей.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from typing import TYPE_CHECKING, Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import active_members, invalid_input
from hospitality.modules.memos.codec import memo_form
from hospitality.modules.memos.execution_state import execution_rows, progress
from hospitality.modules.memos.models import Memo, MemoStatus
from hospitality.modules.memos.route_journal import journal_routes
from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.platform.memo_routes_config import (
    BANQUET_KINDS,
    MAX_CHAIN_STEPS,
    MAX_MEMO_ROUTES,
    MAX_ROUTE_STEPS,
    ExecutionChains,
    ExecutionDocument,
    ExecutionStep,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
    PaymentMethod,
    RouteAuthors,
    RouteBody,
    RouteKey,
    RouteName,
    RoutePeople,
    RouteTitle,
    ensure_valid_memo_routes,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# Цепочки исполнения: по способу оплаты и выплата — `ExecutionChains.of`.
_CHAINS: Final = (*PaymentMethod, None)
_KIND_ORDER: Final = tuple(MemoRouteKind)


def _keys_listed_once(steps: Iterable[ExecutionStepInput]) -> None:
    keys = [step.key for step in steps if step.key is not None]
    if len(set(keys)) != len(keys):
        raise ValueError("execution step listed twice")


class ExecutionStepInput(BaseModel):
    """Шаг исполнения с экрана: `key` — прежнего шага, у нового — None."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: RouteKey | None = None
    title: RouteTitle
    people_ids: RoutePeople
    document: ExecutionDocument | None = None


# Ключи, что были на странице: шаги двух цепочек денежной записки или порядки выплат и их цепочка.
# None — не сверять: так зовут модуль его тесты, а экран шлёт всегда (`memos_execution_api.py`).
SeenKeys = tuple[RouteKey, ...] | None
SEEN_PAYMENT_MAX: Final = 2 * MAX_CHAIN_STEPS
SEEN_PAYOUT_MAX: Final = MAX_MEMO_ROUTES + MAX_CHAIN_STEPS


class PaymentRouteInput(BaseModel):
    """Порядок денежной записки целиком: шаги подписи после этапов и обе цепочки исполнения."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    steps: tuple[MemoRouteStep, ...] = Field(min_length=1, max_length=MAX_ROUTE_STEPS)
    cash: tuple[ExecutionStepInput, ...] = Field(min_length=1, max_length=MAX_CHAIN_STEPS)
    invoice: tuple[ExecutionStepInput, ...] = Field(min_length=1, max_length=MAX_CHAIN_STEPS)
    seen: SeenKeys = Field(default=None, max_length=SEEN_PAYMENT_MAX)

    @model_validator(mode="after")
    def _keys_once(self) -> Self:
        _keys_listed_once((*self.cash, *self.invoice))
        return self


class PayoutRouteInput(BaseModel):
    """Порядок выплаты одной службы: `key` — прежнего порядка, у нового — None."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: RouteKey | None = None
    title: RouteName
    body: RouteBody
    author_ids: RouteAuthors = Field(min_length=1)
    steps: tuple[MemoRouteStep, ...] = Field(min_length=1, max_length=MAX_ROUTE_STEPS)


class PayoutRoutesInput(BaseModel):
    """Все порядки выплат и цепочка исполнения, одна на них; порядков нет — выплат не подают."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    routes: tuple[PayoutRouteInput, ...] = Field(max_length=MAX_MEMO_ROUTES)
    payroll: tuple[ExecutionStepInput, ...] = Field(min_length=1, max_length=MAX_CHAIN_STEPS)
    seen: SeenKeys = Field(default=None, max_length=SEEN_PAYOUT_MAX)

    @model_validator(mode="after")
    def _keys_once(self) -> Self:
        _keys_listed_once(self.payroll)
        keys = [route.key for route in self.routes if route.key is not None]
        if len(set(keys)) != len(keys):
            raise ValueError("route listed twice")
        return self


def new_key(taken: set[str], prefix: str) -> str:
    while True:
        key = f"{prefix}{uuid.uuid4().hex[:8]}"
        if key not in taken:
            taken.add(key)
            return key


def _chain(
    steps: Iterable[ExecutionStepInput], known: set[str], taken: set[str]
) -> tuple[ExecutionStep, ...]:
    """Прежний ключ сохраняется, только если такой шаг есть в настройке под блокировкой."""
    return tuple(
        ExecutionStep(
            key=step.key if step.key in known else new_key(taken, "s"),
            title=step.title,
            people_ids=step.people_ids,
            document=step.document,
        )
        for step in steps
    )


def _same_as_seen(seen: SeenKeys, current: Iterable[str]) -> None:
    """Страница видела не те порядки и шаги, что у отеля сейчас, — `stale`: обновить страницу."""
    if seen is not None and set(seen) != set(current):
        raise invalid_input("memo_routes", "stale")


def _payment(config: TenantConfig) -> MemoRoute | None:
    return next((r for r in config.memo_routes if r.kind is MemoRouteKind.PAYMENT), None)


def route_signers(route: MemoRoute | None) -> set[uuid.UUID]:
    return {user_id for step in (route.steps if route else ()) for user_id in step.people_ids}


def _payouts(config: TenantConfig) -> tuple[MemoRoute, ...]:
    return tuple(r for r in config.memo_routes if r.kind is MemoRouteKind.PAYOUT)


def taken_keys(config: TenantConfig) -> tuple[set[str], set[str]]:
    """Ключи шагов исполнения и все занятые: порядков, шагов и шаблонов."""
    known = {step.key for step in config.memo_execution_chains.steps()}
    taken = known | {route.key for route in config.memo_routes}
    return known, taken | {template.key for template in config.memo_templates}


def with_routes(
    config: TenantConfig,
    kinds: Collection[MemoRouteKind],
    routes: Iterable[MemoRoute],
    **fields: object,
) -> TenantConfig:
    """Порядки видов `kinds` — новые, остальные — прежние: карточки друг друга не трогают."""
    kept = [route for route in config.memo_routes if route.kind not in kinds]
    changed = tuple(sorted([*kept, *routes], key=lambda route: _KIND_ORDER.index(route.kind)))
    ensure_valid_memo_routes(changed, ())  # предел числа порядков; ключи шаблонов обошёл `new_key`
    return config.model_copy(update={"memo_routes": changed, **fields})


def _with_payment(config: TenantConfig, settings: PaymentRouteInput) -> TenantConfig:
    chains = config.memo_execution_chains
    _same_as_seen(settings.seen, (step.key for step in (*chains.cash, *chains.invoice)))
    before = _payment(config)
    known, taken = taken_keys(config)
    route = MemoRoute(
        key=before.key if before is not None else new_key(taken, "r"),
        kind=MemoRouteKind.PAYMENT,
        steps=settings.steps,
    )
    chains = ExecutionChains(
        cash=_chain(settings.cash, known, taken),
        invoice=_chain(settings.invoice, known, taken),
        payroll=config.memo_execution_chains.payroll,
    )
    return with_routes(config, (MemoRouteKind.PAYMENT,), (route,), memo_execution_chains=chains)


def _with_payouts(config: TenantConfig, settings: PayoutRoutesInput) -> TenantConfig:
    """Порядок сохраняет ключ, если он и есть порядок выплаты: ключ лежит в записках."""
    kept = {route.key for route in _payouts(config)}
    payroll_keys = (step.key for step in config.memo_execution_chains.payroll)
    _same_as_seen(settings.seen, (*kept, *payroll_keys))
    known, taken = taken_keys(config)
    payouts = tuple(
        MemoRoute(
            key=item.key if item.key in kept else new_key(taken, "r"),
            kind=MemoRouteKind.PAYOUT,
            steps=item.steps,
            title=item.title,
            body=item.body,
            author_ids=item.author_ids,
        )
        for item in settings.routes
    )
    before = config.memo_execution_chains
    chains = ExecutionChains(
        cash=before.cash, invoice=before.invoice, payroll=_chain(settings.payroll, known, taken)
    )
    return with_routes(config, (MemoRouteKind.PAYOUT,), payouts, memo_execution_chains=chains)


def _own_steps(
    user_id: uuid.UUID, config: TenantConfig
) -> dict[str, tuple[PaymentMethod | None, ExecutionStep]]:
    """Шаги исполнения, где он стоит, — с цепочкой каждого."""
    return {
        step.key: (method, step)
        for method in _CHAINS
        for step in config.memo_execution_chains.of(method)
        if user_id in step.people_ids
    }


def _own_step_kept(
    old: tuple[PaymentMethod | None, ExecutionStep],
    new: tuple[PaymentMethod | None, ExecutionStep],
    active: Collection[uuid.UUID],
) -> bool:
    """Свой шаг прежний: цепочка, документ и действующие коллеги; добавить коллегу — можно."""
    left = set(old[1].people_ids) & set(active) - set(new[1].people_ids)
    return old[0] is new[0] and old[1].document is new[1].document and not left


def _check_self(
    user_id: uuid.UUID,
    before: TenantConfig,
    after: TenantConfig,
    active: Collection[uuid.UUID],
) -> None:
    old, new = _own_steps(user_id, before), _own_steps(user_id, after)
    routes = {route.key: route for route in before.memo_routes}
    signs = [route for route in after.memo_routes if user_id in route_signers(route)]
    approves = after.memo_banquets.standard_approver_id == user_id
    if (
        new.keys() - old.keys()
        or any(user_id not in route_signers(routes.get(route.key)) for route in signs)
        or (approves and before.memo_banquets.standard_approver_id != user_id)
    ):
        raise invalid_input("memo_routes", "not_self")
    if not all(_own_step_kept(old[key], step, active) for key, step in new.items()):
        raise invalid_input("memo_routes", "own_step")
    banquets = set(after.memo_banquets.author_ids) - set(before.memo_banquets.author_ids)
    if any(
        set(route.author_ids) - set(routes[route.key].author_ids)
        or (banquets and route.kind in BANQUET_KINDS)
        for route in signs
    ):
        raise invalid_input("memo_routes", "own_route")


async def _waiting_steps(session: AsyncSession) -> Counter[str]:
    """Сколько незавершённых записок ещё ждут каждого шага исполнения — открытого и следующих:
    и те, что на подписи, — снимок у них уже есть."""
    counts: Counter[str] = Counter()
    memos = list(
        await session.scalars(
            select(Memo).where(
                Memo.form_ciphertext.is_not(None),
                or_(
                    Memo.status.in_((MemoStatus.SIGNING, MemoStatus.QUESTION, MemoStatus.REVISING)),
                    Memo.execution_step.is_not(None),
                ),
            )
        )
    )
    marks = await execution_rows(session, [memo.id for memo in memos])
    for memo in memos:
        form, state = memo_form(memo), progress(memo, marks[memo.id])
        done = state.done if state is not None else {}
        counts.update(step.key for step in (form.chain if form else ()) if step.key not in done)
    return counts


async def _check_removed(session: AsyncSession, before: TenantConfig, after: TenantConfig) -> None:
    kept = {step.key for step in after.memo_execution_chains.steps()}
    removed = [step for step in before.memo_execution_chains.steps() if step.key not in kept]
    if not removed:
        return
    waiting = await _waiting_steps(session)
    busy = [
        {"field": step.key, "reason": "step_in_use", "count": waiting[step.key]}
        for step in removed
        if waiting[step.key]
    ]
    if busy:
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message="Request validation failed",
            status_code=422,
            details=busy,
        )


async def save_routes(
    staff: StaffContext,
    change: Callable[[TenantConfig], TenantConfig],
    named: Callable[[TenantConfig], set[uuid.UUID]],
) -> TenantConfig:
    """Сохранить правку `change`; «было → стало» в «Журнал изменений» — той же транзакцией
    (`route_journal.py`). Проверки шагов — под блокировкой строки тенанта: отправляемая записка
    держит её до своего конца (`signing._hold_chain`), и правка видит её снимок. `named` — люди
    сохраняемой карточки: ушедший из соседней этой не мешает. Схема отказала (человек на двух шагах
    подписи, документ не у одного шага цепочки, людей или порядков больше предела) —
    ERR-PLATFORM-002 `invalid`."""
    active = await active_members(staff.tenant_id)
    before: list[TenantConfig] = []

    def mutate(config: TenantConfig) -> TenantConfig:
        before.append(config)
        try:
            return change(config)
        except ValueError:  # и `ValidationError` схемы
            raise invalid_input("memo_routes", "invalid") from None

    async with session_scope() as session:
        after = await mutate_tenant_config(session, staff.tenant_id, mutate)
        if named(after) - set(active):
            raise invalid_input("memo_routes", "not_a_member")
        _check_self(staff.user_id, before[0], after, active)
        await _check_removed(session, before[0], after)
        await journal_routes(session, staff, before[0], after)
    return after


def _executors(steps: Iterable[ExecutionStep]) -> set[uuid.UUID]:
    return {user_id for step in steps for user_id in step.people_ids}


async def save_payment_route(staff: StaffContext, settings: PaymentRouteInput) -> ExecutionChains:
    """Сохранить порядок денежной записки целиком, порядки выплат не трогая. Вернуть цепочки:
    ключи новых шагов экран запоминает, чтобы второе сохранение не завело те же шаги заново."""

    def named(config: TenantConfig) -> set[uuid.UUID]:
        chains = config.memo_execution_chains
        return route_signers(_payment(config)) | _executors((*chains.cash, *chains.invoice))

    after = await save_routes(staff, lambda config: _with_payment(config, settings), named)
    chains = after.memo_execution_chains
    logger.info(
        "memo_routes_saved",
        kind=MemoRouteKind.PAYMENT.value,
        signing_steps=len(settings.steps),
        execution_steps=len(chains.cash) + len(chains.invoice),
        user_id=str(staff.user_id),
    )
    return chains


async def save_payout_routes(
    staff: StaffContext, settings: PayoutRoutesInput
) -> tuple[tuple[MemoRoute, ...], tuple[ExecutionStep, ...]]:
    """Сохранить порядки выплат целиком: что на экране, то и станет порядками отеля. Убранный
    порядок пропадает из черновика, отправленные по нему записки идут дальше по своему снимку.
    Вернуть порядки и цепочку в порядке экрана — ради ключей новых."""

    def named(config: TenantConfig) -> set[uuid.UUID]:
        people = _executors(config.memo_execution_chains.payroll)
        for route in _payouts(config):
            people |= route_signers(route) | set(route.author_ids)
        return people

    after = await save_routes(staff, lambda config: _with_payouts(config, settings), named)
    routes, payroll = _payouts(after), after.memo_execution_chains.payroll
    logger.info(
        "memo_routes_saved",
        kind=MemoRouteKind.PAYOUT.value,
        routes=len(routes),
        signing_steps=sum(len(route.steps) for route in routes),
        execution_steps=len(payroll),
        user_id=str(staff.user_id),
    )
    return routes, payroll
