"""«Взамен» в обратную сторону (spec 0077 §3.6, spec 0117 §6): какой запиской заменена эта. Сама
ссылка стоит в подписанном новой (`memos.based_on_id`), у прежней её нет — она находится выборкой.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.models import Memo, MemoKind


async def replaced_by(session: AsyncSession, memo_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Номер записки, отправленной взамен, по id прежней; отправляли не одну — последней. Ещё не
    отправлена — в ответе нет: черновик видит только автор. У объяснительной ссылка значит
    «дополняет», а не «взамен», — её здесь нет."""
    rows = await session.execute(
        select(Memo.based_on_id, Memo.number)
        .where(
            Memo.based_on_id.in_(list(memo_ids)),
            Memo.kind == MemoKind.MEMO,
            Memo.number.is_not(None),
        )
        .order_by(Memo.sent_at, Memo.id)
    )
    return {source: number for source, number in rows if source is not None and number is not None}
