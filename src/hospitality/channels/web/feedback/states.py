"""Оценка под сообщениями страницы (spec 0076 §5): poll и история несут поле `feedback`.

Сообщение итога знает свою заявку (`messages.request_id`, его пишет только
`notify_guest_on_request_closed`); что из этого можно оценить — решает домен: только
`done` этого Stay и только у отеля с включёнными оценками. У сообщений без заявки —
ни одного запроса в базу. Сбой оценок не роняет историю (#1687): без страховки 500 на
старте страницы уводил гостя на экран кода — пропадают только кнопки, чат остаётся.

Так же — кнопки под вопросом после итога жалобы (spec 0119 §5): вопрос знает карточку дела.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from hospitality.channels.web.schemas import ComplaintQuestionRef, MessageFeedback
from hospitality.modules.feedback import api as feedback_api
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def message_feedback(
    request_ids: Iterable[uuid.UUID | None], *, stay_id: uuid.UUID
) -> dict[uuid.UUID, MessageFeedback]:
    """Состояние виджета по заявкам сообщений страницы; заявка без виджета — не в словаре."""
    ids = {request_id for request_id in request_ids if request_id is not None}
    if not ids:
        return {}
    try:
        states = await feedback_api.feedback_states(ids, stay_id=stay_id)
    except Exception as error:  # страховка истории: любой сбой оценок, а не список известных
        logger.warning("web_feedback_states_failed", error_type=type(error).__name__)
        return {}
    return {
        request_id: MessageFeedback(
            request_id=request_id,
            rating=state.rating,
            commented=state.commented,
            passed_to_staff=state.passed_to_staff,
        )
        for request_id, state in states.items()
    }


async def complaint_questions(
    card_ids: Iterable[uuid.UUID | None], *, stay_id: uuid.UUID
) -> dict[uuid.UUID, ComplaintQuestionRef]:
    """Вопросы после итога жалобы, на которые гость ещё не ответил: карточка → дело."""
    ids = {card_id for card_id in card_ids if card_id is not None}
    if not ids:
        return {}
    try:
        waiting = await feedback_api.questions_awaiting_answer(ids, stay_id=stay_id)
    except Exception as error:  # та же страховка истории, что у оценок
        logger.warning("web_complaint_questions_failed", error_type=type(error).__name__)
        return {}
    return {
        card_id: ComplaintQuestionRef(complaint_id=complaint_id)
        for card_id, complaint_id in waiting.items()
    }
