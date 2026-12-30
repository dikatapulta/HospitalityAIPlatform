"""Дело о жалобе и диалог гостя (spec 0119 §3, §5): кому диалог закрыт и вопрос после итога."""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy import or_, select

from hospitality.modules.feedback.complaint_access import load_complaints_config, reads_complaints
from hospitality.modules.feedback.complaint_schemas import ComplaintQuestion, ComplaintStaff
from hospitality.modules.feedback.models import (
    Complaint,
    ComplaintAnswer,
    ComplaintCause,
    ComplaintRequest,
    ComplaintSource,
)
from hospitality.modules.requests import api as requests_api
from hospitality.platform.staff_services import RECEPTION_SERVICE_KEY
from hospitality.shared.db import session_scope

# Кого спрашивают в чате; за форму по QR и запись сотрудника ответ вносит ответственный.
_ASKED_SOURCES = (ComplaintSource.GUEST_CHAT, ComplaintSource.RATING)


async def hidden_conversation_ids(*, by: ComplaintStaff) -> set[uuid.UUID]:
    """Диалоги, которых этот сотрудник в «Диалогах» не видит: в них жалуются на сотрудника или
    на ресепшен. Службе жалоб и менеджеру открыто всё — пусто.

    Метка дела и его нынешние причина со службой: ответственный мог исправить их позже.
    """
    if reads_complaints(await load_complaints_config(), by):
        return set()
    about_reception = [
        category.id
        for category in await requests_api.list_categories()
        if category.key == RECEPTION_SERVICE_KEY
    ]
    async with session_scope() as session:
        rows = await session.scalars(
            select(Complaint.conversation_id).where(
                Complaint.conversation_id.is_not(None),
                or_(
                    Complaint.hides_conversation,
                    Complaint.cause == ComplaintCause.EMPLOYEE,
                    Complaint.category_id.in_(about_reception),
                ),
            )
        )
        return {conversation_id for conversation_id in rows if conversation_id is not None}


async def question_after_outcome(complaint_id: uuid.UUID) -> ComplaintQuestion | None:
    """Вопрос «Сейчас всё хорошо?»; None — спрашивать некого или поздно: дело снова открыли или
    сняли, ответ уже есть, жалоба не из чата, связь с гостем стёрта сроком."""
    async with session_scope() as session:
        row = await session.get(Complaint, complaint_id)
        if (
            row is None
            or row.stay_id is None
            or row.source not in _ASKED_SOURCES
            or not _awaits_answer(row)
            or row.guest_answer is not None
        ):
            return None
        rated = (
            await session.scalar(
                select(ComplaintRequest.request_id)
                .where(ComplaintRequest.complaint_id == row.id)
                .order_by(ComplaintRequest.created_at, ComplaintRequest.id)
                .limit(1)
            )
            if row.source is ComplaintSource.RATING
            else None
        )
        return ComplaintQuestion(
            complaint_id=row.id,
            number=row.number,
            card_request_id=row.card_request_id,
            stay_id=row.stay_id,
            conversation_id=row.conversation_id,
            rated_request_id=rated,
            language=row.language,
        )


async def questions_awaiting_answer(
    card_ids: Collection[uuid.UUID], *, stay_id: uuid.UUID
) -> dict[uuid.UUID, uuid.UUID]:
    """Под каким сообщением ещё нужны кнопки: карточка вопроса → дело этого проживания.

    Ответ «не решено» меняет карточку, и прежний вопрос из ответа уходит сам. Не завелась новая
    карточка (сбой) — кнопки остаются: повтор «Нет» зовёт людей ещё раз.
    """
    if not card_ids:
        return {}
    asked = set(card_ids)
    async with session_scope() as session:
        rows = await session.scalars(
            select(Complaint).where(
                Complaint.stay_id == stay_id,
                or_(Complaint.card_request_id.in_(asked), Complaint.replaced_card_id.in_(asked)),
            )
        )
        found: dict[uuid.UUID, uuid.UUID] = {}
        for row in rows:
            if _awaits_answer(row) and row.card_request_id in asked:
                found[row.card_request_id] = row.id
            elif (
                row.guest_answer is ComplaintAnswer.NOT_RESOLVED
                and not row.card_created
                and row.replaced_card_id is not None
            ):
                found[row.replaced_card_id] = row.id
    return found


def _awaits_answer(row: Complaint) -> bool:
    """Дело закрыто итогом (у снятого итога нет), а гость сам ещё не ответил."""
    return (
        row.closed_at is not None
        and row.outcome is not None
        and row.guest_answer in (None, ComplaintAnswer.NO_ANSWER)
    )
