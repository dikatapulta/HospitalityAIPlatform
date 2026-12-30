"""Гость нажал кнопку под «Сейчас всё хорошо?» в веб-чате (spec 0119 §5).

Записывает ответ домен (`feedback.record_guest_answer`): чужое дело — 404, уже отвеченное —
409, людей позвать не вышло — 503, и «передали» гость не увидит. Ответ отеля — исходящее
сообщение диалога, а не надпись на странице: оно переживает перезагрузку, и его видят модель и
тот, кто читает диалог из дела.
"""

from __future__ import annotations

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from hospitality.channels.common import complaint_question
from hospitality.channels.common.models import Message
from hospitality.channels.common.store import ensure_conversation, record_outbound_message
from hospitality.channels.web.feedback.schemas import ComplaintAnswerBody, ComplaintAnswerResult
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.guests import api as guests_api
from hospitality.shared.db import session_scope

_CHANNEL = "web"


async def answer_complaint_question(
    body: ComplaintAnswerBody, *, session: guests_api.ActiveGuestSession
) -> ComplaintAnswerResult:
    """Записать ответ и вернуть сообщение отеля; повтор кнопки — то же сообщение (P-8)."""
    answer = feedback_api.ComplaintAnswer(body.answer)
    case = await feedback_api.record_guest_answer(
        body.complaint_id, answer, stay_id=session.stay_id
    )
    text = complaint_question.thanks_text(answer, case.language)
    conversation_id = await ensure_conversation(
        _CHANNEL, str(session.guest_identity_id), guest_identity_id=session.guest_identity_id
    )
    # Момент ответа — у каждого свой: дело открыли, закрыли и спросили снова.
    asked_at = case.answered_at.isoformat() if case.answered_at is not None else ""
    key = f"guest:complaint_answer:{case.id}:{asked_at}"
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id")
    try:
        message_id = await record_outbound_message(
            conversation_id,
            text,
            correlation_id if isinstance(correlation_id, str) else "",
            external_message_id=None,
            idempotency_key=key,
        )
    except IntegrityError:
        async with session_scope() as db:
            message_id = (
                await db.scalars(select(Message.id).where(Message.idempotency_key == key))
            ).one()
    return ComplaintAnswerResult(message_id=message_id, text=text)
