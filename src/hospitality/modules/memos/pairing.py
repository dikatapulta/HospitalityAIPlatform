"""Пара записки у другого модуля — закупка бюджета (spec 0093 §4, ADR-027 §3).

Записка о соседях не знает: кабинет передаёт действию функцию, и она выполняется в той же
транзакции, под блокировкой записки, — канон `on_create` у `shift_handover.store.ensure`.
Отказ функции откатывает действие целиком: записка не ушла, номер не занят. Порядок
блокировок один у всех путей: сначала записка, потом её пара.

- `DraftHook` — черновик записан (новый или правка): сессия, id записки;
- `StepHook` — отправка, ответ получателя или отзыв: сессия, `MemoStep`;
- `CopyHook` — «Создать новую на основе этой»: сессия, id прежней, id новой.

Страховке воркера, сверяющей пары, — статусы записок отеля: сразу многих (`memo_statuses`)
и одной под блокировкой (`locked_memo_status`), чтобы не разойтись с идущим действием.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.models import Memo, MemoStatus


@dataclass(frozen=True)
class MemoStep:
    """Что сделало действие: статус — уже новый. `sent` — это отправка; `signer_ids` —
    получатели на подпись, у отправки — собранный ею маршрут."""

    memo_id: uuid.UUID
    status: MemoStatus
    sent: bool
    number: str | None
    template_key: str | None
    signer_ids: tuple[uuid.UUID, ...]


DraftHook = Callable[[AsyncSession, uuid.UUID], Awaitable[None]]
StepHook = Callable[[AsyncSession, MemoStep], Awaitable[None]]
CopyHook = Callable[[AsyncSession, uuid.UUID, uuid.UUID], Awaitable[None]]


async def follow_step(
    session: AsyncSession,
    hook: StepHook | None,
    memo: Memo,
    signer_ids: Collection[uuid.UUID],
    *,
    sent: bool,
) -> None:
    if hook is None:
        return
    await session.flush()
    await hook(
        session,
        MemoStep(
            memo_id=memo.id,
            status=memo.status,
            sent=sent,
            number=memo.number,
            template_key=memo.template_key,
            signer_ids=tuple(signer_ids),
        ),
    )


async def memo_statuses(
    session: AsyncSession, memo_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, MemoStatus]:
    """Статусы записок текущего отеля; удалённой по сроку в ответе нет."""
    if not memo_ids:
        return {}
    rows = await session.execute(select(Memo.id, Memo.status).where(Memo.id.in_(set(memo_ids))))
    return {memo_id: status for memo_id, status in rows}


async def locked_memo_status(session: AsyncSession, memo_id: uuid.UUID) -> MemoStatus | None:
    """Статус записки под её блокировкой: идущее действие закончится раньше ответа."""
    return await session.scalar(select(Memo.status).where(Memo.id == memo_id).with_for_update())
