"""Настройка порядка денежной записки (spec 0117 §3, #1883): что вправе сохранить менеджер.

Настройка — данные отеля (`platform/memo_routes_config.py`), правка — `mutate_tenant_config` под
блокировкой строки тенанта. Люди на шагах читают записки и отмечают выдачу денег, поэтому:
- себя менеджер не добавляет — `not_self`: это делает другой менеджер или суперадмин. Поставленный
  другим остаётся, и правка соседнего шага ему не мешает; у своего шага исполнения способ и
  документ меняет и действующих коллег снимает тоже другой менеджер — `own_step`;
- на шаге — только действующие сотрудники отеля, `not_a_member`;
- шаг исполнения, который ещё не отмечен хоть у одной незавершённой записки, не удаляется —
  `step_in_use`: он в её снимке, и без людей записка на нём встала бы.
Пароль того, кто сохраняет, спрашивает экран (как у «Возврата депозита», sec#44). В логах — число
шагов и кто; без названий и людей.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import active_members, invalid_input
from hospitality.modules.memos.codec import memo_form
from hospitality.modules.memos.execution_state import execution_rows, progress
from hospitality.modules.memos.models import Memo, MemoStatus
from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.platform.memo_routes_config import (
    MAX_CHAIN_STEPS,
    MAX_ROUTE_STEPS,
    ExecutionChains,
    ExecutionDocument,
    ExecutionStep,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
    PaymentMethod,
    RouteKey,
    RoutePeople,
    RouteTitle,
)
from hospitality.platform.models import StaffAction
from hospitality.platform.staff_actions import StaffActionRecord, record_staff_action
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


class ExecutionStepInput(BaseModel):
    """Шаг исполнения с экрана: `key` — прежнего шага, у нового — None."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: RouteKey | None = None
    title: RouteTitle
    people_ids: RoutePeople
    document: ExecutionDocument | None = None


class PaymentRouteInput(BaseModel):
    """Порядок денежной записки целиком: шаги подписи после этапов и обе цепочки исполнения."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    steps: tuple[MemoRouteStep, ...] = Field(min_length=1, max_length=MAX_ROUTE_STEPS)
    cash: tuple[ExecutionStepInput, ...] = Field(min_length=1, max_length=MAX_CHAIN_STEPS)
    invoice: tuple[ExecutionStepInput, ...] = Field(min_length=1, max_length=MAX_CHAIN_STEPS)

    @model_validator(mode="after")
    def _keys_once(self) -> Self:
        keys = [step.key for step in (*self.cash, *self.invoice) if step.key is not None]
        if len(set(keys)) != len(keys):
            raise ValueError("execution step listed twice")
        return self


def _new_key(taken: set[str], prefix: str) -> str:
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
            key=step.key if step.key in known else _new_key(taken, "s"),
            title=step.title,
            people_ids=step.people_ids,
            document=step.document,
        )
        for step in steps
    )


def _payment(config: TenantConfig) -> MemoRoute | None:
    return next((r for r in config.memo_routes if r.kind is MemoRouteKind.PAYMENT), None)


def _signers(route: MemoRoute | None) -> set[uuid.UUID]:
    return {user_id for step in (route.steps if route else ()) for user_id in step.people_ids}


def _updated(config: TenantConfig, settings: PaymentRouteInput) -> TenantConfig:
    """Настройка с новым порядком; схема отказала (человек на двух шагах подписи, документ не у
    одного шага цепочки, людей больше предела) — ERR-PLATFORM-002 `invalid`."""
    before = _payment(config)
    known = {step.key for step in config.memo_execution_chains.steps()}
    taken = known | {route.key for route in config.memo_routes}
    taken |= {template.key for template in config.memo_templates}
    try:
        route = MemoRoute(
            key=before.key if before is not None else _new_key(taken, "r"),
            kind=MemoRouteKind.PAYMENT,
            steps=settings.steps,
        )
        chains = ExecutionChains(
            cash=_chain(settings.cash, known, taken), invoice=_chain(settings.invoice, known, taken)
        )
    except ValidationError:
        raise invalid_input("memo_routes", "invalid") from None
    others = tuple(r for r in config.memo_routes if r.kind is not MemoRouteKind.PAYMENT)
    return config.model_copy(
        update={"memo_routes": (route, *others), "memo_execution_chains": chains}
    )


def _own_steps(
    user_id: uuid.UUID, config: TenantConfig
) -> dict[str, tuple[PaymentMethod, ExecutionStep]]:
    """Шаги исполнения, где он стоит, — со способом оплаты каждого."""
    return {
        step.key: (method, step)
        for method in PaymentMethod
        for step in config.memo_execution_chains.of(method)
        if user_id in step.people_ids
    }


def _own_step_kept(
    old: tuple[PaymentMethod, ExecutionStep],
    new: tuple[PaymentMethod, ExecutionStep],
    active: Collection[uuid.UUID],
) -> bool:
    """Свой шаг прежний: способ, документ и действующие коллеги; добавить коллегу — можно."""
    left = set(old[1].people_ids) & set(active) - set(new[1].people_ids)
    return old[0] is new[0] and old[1].document is new[1].document and not left


def _check_self(
    user_id: uuid.UUID,
    before: TenantConfig,
    after: TenantConfig,
    active: Collection[uuid.UUID],
) -> None:
    old, new = _own_steps(user_id, before), _own_steps(user_id, after)
    if user_id in _signers(_payment(after)) - _signers(_payment(before)) or new.keys() - old.keys():
        raise invalid_input("memo_routes", "not_self")
    if not all(_own_step_kept(old[key], step, active) for key, step in new.items()):
        raise invalid_input("memo_routes", "own_step")


async def _waiting_steps(session: AsyncSession) -> Counter[str]:
    """Сколько незавершённых записок ещё ждут каждого шага исполнения — открытого и следующих:
    и те, что на подписи, — снимок у них уже есть."""
    counts: Counter[str] = Counter()
    memos = list(
        await session.scalars(
            select(Memo).where(
                Memo.form_ciphertext.is_not(None),
                or_(
                    Memo.status.in_((MemoStatus.SIGNING, MemoStatus.QUESTION)),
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


async def save_payment_route(staff: StaffContext, settings: PaymentRouteInput) -> ExecutionChains:
    """Сохранить порядок денежной записки целиком; строка «Журнала изменений» — той же
    транзакцией. Проверки шагов — под блокировкой строки тенанта: отправляемая записка держит её
    до своего конца (`signing._hold_chain`), и правка видит её снимок. Вернуть цепочки: ключи новых
    шагов экран запоминает, чтобы второе сохранение не завело те же шаги заново."""
    active = await active_members(staff.tenant_id)
    before: list[TenantConfig] = []

    def mutate(config: TenantConfig) -> TenantConfig:
        before.append(config)
        return _updated(config, settings)

    async with session_scope() as session:
        after = await mutate_tenant_config(session, staff.tenant_id, mutate)
        steps = after.memo_execution_chains.steps()
        people = _signers(_payment(after)) | {uid for step in steps for uid in step.people_ids}
        if people - set(active):
            raise invalid_input("memo_routes", "not_a_member")
        _check_self(staff.user_id, before[0], after, active)
        await _check_removed(session, before[0], after)
        record_staff_action(
            session, staff.actor(), StaffActionRecord(action=StaffAction.MEMO_ROUTES_SAVED)
        )
    logger.info(
        "memo_routes_saved",
        signing_steps=len(settings.steps),
        execution_steps=len(steps),
        user_id=str(staff.user_id),
    )
    return after.memo_execution_chains
