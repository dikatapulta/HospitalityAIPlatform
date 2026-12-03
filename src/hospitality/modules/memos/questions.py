"""Вопрос получателя и ответ автора (spec 0077 §3.4, #1278).

Переписка, а не подпись: записку она не двигает и не закрывает, поэтому без окна
подтверждения (решение окна — founder-review PR #1280). Вопрос задаёт получатель
текущего этапа, ещё не ответивший; записка встаёт в `question` — никто не подписывает,
пока автор не ответит. Ответ возвращает её в `signing`, и спросивший решает снова.
В логах — id записи; текстов нет (§8).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select

from hospitality.modules.memos.access import (
    load_visible,
    not_found,
    reached,
    require_author,
    wrong_state,
)
from hospitality.modules.memos.codec import seal_question
from hospitality.modules.memos.models import MemoQuestion, MemoStatus, SignatureRole
from hospitality.modules.memos.schemas import MemoText
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def ask_question(staff: StaffContext, memo_id: uuid.UUID, text: MemoText) -> None:
    """«Вопрос» получателя своего этапа: записка ждёт ответа автора. До своего этапа —
    ERR-MEMO-001 (записки он не видит), не по статусу или уже ответил — ERR-MEMO-002."""
    async with session_scope() as session:
        memo, rows = await load_visible(session, staff, memo_id, lock=True)
        own = next(
            (r for r in rows if r.user_id == staff.user_id and r.role is SignatureRole.SIGNER),
            None,
        )
        if own is None or not reached(memo, own):
            raise not_found()
        if (
            memo.status is not MemoStatus.SIGNING
            or own.response is not None
            or own.stage != memo.current_stage
        ):
            raise wrong_state()
        question = MemoQuestion(
            id=uuid.uuid4(), tenant_id=memo.tenant_id, memo_id=memo.id, asked_by_id=staff.user_id
        )
        question.question_ciphertext = seal_question(question, "question_ciphertext", text.text)
        question.asked_at = utc_now()
        session.add(question)
        memo.status = MemoStatus.QUESTION
        memo.updated_at = question.asked_at
    logger.info("memo_question_asked", memo_id=str(memo_id), stage=memo.current_stage)


async def answer_question(staff: StaffContext, memo_id: uuid.UUID, text: MemoText) -> uuid.UUID:
    """«Ответить» автора: записка снова на подписи у того же этапа. Возвращает id
    спросившего — кому пуш об ответе."""
    async with session_scope() as session:
        memo, _ = await load_visible(session, staff, memo_id, lock=True)
        require_author(memo, staff, MemoStatus.QUESTION)
        question = await session.scalar(
            select(MemoQuestion)
            .where(MemoQuestion.memo_id == memo.id, MemoQuestion.answered_at.is_(None))
            .order_by(MemoQuestion.asked_at.desc())
            .limit(1)
        )
        if question is None:  # статус `question` без открытого вопроса — данные испорчены
            raise wrong_state()
        question.answer_ciphertext = seal_question(question, "answer_ciphertext", text.text)
        question.answered_at = utc_now()
        memo.status = MemoStatus.SIGNING
        memo.updated_at = question.answered_at
        asker = question.asked_by_id
    logger.info("memo_question_answered", memo_id=str(memo_id))
    return asker
