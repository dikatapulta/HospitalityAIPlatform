"""Перевод жалобы для персонала — подписчик `complaint.opened` (spec 0119 §6, issue #1939).

Один вызов `translate_for_staff` на новые слова гостя, из своего кошелька (`complaints`).
Модель назначения пуста — перевода нет, в деле виден оригинал: так жалобы и рождаются. Что
переводить и свеж ли ещё текст, решает `modules/feedback`; контакт гостя и номер комнаты в
модель не уходят. Сбой модели дела не касается: оно уже у людей, перевод — удобство (§7.8).
"""

from __future__ import annotations

import uuid
from typing import Final

from hospitality.ai.gateway.api import Deadline, LlmProvider
from hospitality.ai.translation import translate_for_staff
from hospitality.modules.feedback import api as feedback_api
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Подписчик общего цикла воркера: зависшая модель не держит очередь (spec 0055 §5).
_DEADLINE_SECONDS: Final = 10.0


async def handle_complaint_opened(event: feedback_api.ComplaintOpened) -> None:
    """Подписчик воркера (доставка события ставит `tenant_context`)."""
    await translate_complaint(event.complaint_id)


async def translate_complaint(
    complaint_id: uuid.UUID, *, provider: LlmProvider | None = None
) -> bool:
    """Перевести новые слова дела; вернуть, записан ли перевод. `provider` подменяют тесты."""
    if not get_settings().llm_model_complaints:
        return False
    source = await feedback_api.text_to_translate(complaint_id)
    if source is None:
        return False
    try:
        translation = await translate_for_staff(
            source,
            provider=provider,
            deadline=Deadline.after(_DEADLINE_SECONDS),
            purpose="complaints",
        )
    except AppError as error:
        logger.warning(
            "complaint_translation_failed", complaint_id=str(complaint_id), error_code=error.code
        )
        return False
    return await feedback_api.save_translation(complaint_id, source=source, translation=translation)
