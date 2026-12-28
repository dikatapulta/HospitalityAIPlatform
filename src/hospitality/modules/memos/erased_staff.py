"""Записки, держащие учётку стёртого сотрудника (spec 0105 §2.3; рунбук subject-requests-staff §8).

Отправленная записка с его участием называет его из учётки (адресат, исполнитель доработки,
участники требования объяснения), а не снимком, как лист подписей, — поэтому, пока такая
запись хранится, имя учётки не обезличивается. Запись уходит своим сроком
(`memo_retention_days`, `retention.py`), и следующий проход обезличит учётку.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy import select, union_all
from sqlalchemy.sql import Subquery

from hospitality.modules.memos.execution_models import MemoExecution
from hospitality.modules.memos.models import Memo, MemoAcknowledgement, MemoDemand, MemoSignature
from hospitality.modules.memos.revision_models import MemoRevisionAssignee
from hospitality.shared.db import session_scope


async def staff_held_by_memos(user_ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """Те из `user_ids`, у кого в текущем отеле есть отправленная запись или требование
    объяснения с участием. Под `tenant_context` вызывающего; только чтение."""
    ids = list(user_ids)
    if not ids:
        return set()
    sent = Memo.sent_at.is_not(None)
    held: Subquery = union_all(
        select(Memo.author_id).where(sent, Memo.author_id.in_(ids)),
        select(Memo.addressee_id).where(sent, Memo.addressee_id.in_(ids)),
        select(MemoSignature.user_id)
        .join(Memo, Memo.id == MemoSignature.memo_id)
        .where(sent, MemoSignature.user_id.in_(ids)),
        select(MemoAcknowledgement.user_id)
        .join(Memo, Memo.id == MemoAcknowledgement.memo_id)
        .where(sent, MemoAcknowledgement.user_id.in_(ids)),
        select(MemoRevisionAssignee.user_id)
        .join(Memo, Memo.id == MemoRevisionAssignee.memo_id)
        .where(sent, MemoRevisionAssignee.user_id.in_(ids)),
        select(MemoExecution.user_id).where(MemoExecution.user_id.in_(ids)),
        select(MemoRevisionAssignee.assigned_by_id)
        .join(Memo, Memo.id == MemoRevisionAssignee.memo_id)
        .where(sent, MemoRevisionAssignee.assigned_by_id.in_(ids)),
        select(MemoDemand.demanded_by_id).where(MemoDemand.demanded_by_id.in_(ids)),
        select(MemoDemand.employee_id).where(MemoDemand.employee_id.in_(ids)),
    ).subquery()
    async with session_scope() as session:
        rows = await session.scalars(select(held.c[0]).distinct())
        return {user_id for user_id in rows if user_id is not None}
