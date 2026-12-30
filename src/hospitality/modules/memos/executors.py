"""Кто исполняет записку и кто её поэтому видит (spec 0117 §5, §9, #1883).

Людей шага берёт нынешняя настройка отеля, а не снимок записки: замена кассира записок не
трогает (ADR-038, «Когда определяются люди»). Исполнитель видит записку:
- пока открыт его шаг;
- если сам ставил по ней отметку;
- если шаг отметил тот, кого на нём больше нет: исправить номер или снять отметку теперь его дело;
- если записка ждала его, а её сняли вместе с мероприятием банкета (spec 0117 §6): он уже знает, что
  должен платить, и обязан узнать, что платить не надо. Такое снятие узнают по строке закрытия
  версии (`memo_banquet_changes`), а не по автору: обычное «Снять с исполнения» уводит записку у
  коллег по шагу, даже если снял её автор, сам стоящий на этом шаге (spec 0117 §8).
Коллега по шагу отметил сам — у остальных записка уходит. Правило одно и записано условием
выборки: его читают и реестр, и доступ к карточке (`access.load_sheet`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping

from sqlalchemy import ColumnElement, exists, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from hospitality.modules.memos.banquet_models import MemoBanquetChange, MemoBanquetMemo
from hospitality.modules.memos.execution_models import ExecutionKind, MemoExecution
from hospitality.modules.memos.models import Memo, MemoStatus
from hospitality.platform.config import load_tenant_config
from hospitality.shared.db import platform_session_scope

# Ключ шага исполнения → кто на нём в настройке сейчас.
StepPeople = Mapping[str, tuple[uuid.UUID, ...]]

# Псевдоним: подзапрос последней отметки шага не должен свестись с внешней выборкой по той же
# таблице (автокорреляция SQLAlchemy).
_Mark = aliased(MemoExecution)


async def step_people(tenant_id: uuid.UUID) -> StepPeople:
    """Люди шагов исполнения по нынешней настройке. Флаг порядков не спрашивают: начатое
    исполнение доводят и после выключения."""
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
    return {step.key: step.people_ids for step in config.memo_execution_chains.steps()}


def own_steps(people: StepPeople, user_id: uuid.UUID) -> list[str]:
    return [key for key, ids in people.items() if user_id in ids]


def awaits_mark(people: StepPeople, user_id: uuid.UUID) -> ColumnElement[bool]:
    """Записка ждёт отметки этого сотрудника — «Ждут меня»."""
    keys = own_steps(people, user_id)
    if not keys:
        return false()
    return (Memo.status == MemoStatus.APPROVED) & Memo.execution_step.in_(keys)


def _marked_by_departed(people: StepPeople, key: str) -> ColumnElement[bool]:
    """Последнюю отметку «Исполнено» на шаге поставил тот, кого на нём больше нет."""
    marker = (
        select(_Mark.user_id)
        .where(
            _Mark.memo_id == Memo.id, _Mark.step_key == key, _Mark.kind == ExecutionKind.DONE.value
        )
        .order_by(_Mark.seq.desc())
        .limit(1)
        .correlate(Memo)
        .scalar_subquery()
    )
    return marker.is_not(None) & marker.not_in(people[key])


def _closed_with_event(keys: Collection[str]) -> ColumnElement[bool]:
    """Записку, ждавшую на его шаге, сняли с исполнения вместе с мероприятием: отметка и закрытие
    версии записки — одно подтверждение (`banquet_changing.py`), и время у них одно."""
    return exists().where(
        MemoExecution.memo_id == Memo.id,
        MemoExecution.kind == ExecutionKind.CANCELLED.value,
        MemoExecution.step_key.in_(keys),
        MemoBanquetMemo.memo_id == Memo.id,
        MemoBanquetChange.banquet_id == MemoBanquetMemo.banquet_id,
        MemoBanquetChange.version == MemoBanquetMemo.version,
        MemoBanquetChange.changed_at == MemoExecution.marked_at,
    )


def seen_by_executor(people: StepPeople, user_id: uuid.UUID) -> ColumnElement[bool]:
    """Исполнитель видит записку — правило из шапки файла."""
    marked = exists().where(MemoExecution.memo_id == Memo.id, MemoExecution.user_id == user_id)
    keys = own_steps(people, user_id)
    if not keys:
        return marked
    return or_(
        awaits_mark(people, user_id),
        marked,
        _closed_with_event(keys),
        *(_marked_by_departed(people, key) for key in keys),
    )


async def is_executor(session: AsyncSession, memo: Memo, user_id: uuid.UUID) -> bool:
    """Видит ли он эту записку как исполнитель; у записки без порядка настройку не читает."""
    if memo.form_ciphertext is None or memo.status is not MemoStatus.APPROVED:
        return False
    people = await step_people(memo.tenant_id)
    found = await session.scalar(
        select(Memo.id).where(Memo.id == memo.id, seen_by_executor(people, user_id))
    )
    return found is not None
