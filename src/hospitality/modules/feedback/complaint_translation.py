"""Перевод жалобы для персонала: что переводить и куда записать (spec 0119 §6).

Сам перевод — вызов модели — делает слой `ai/` (`ai/complaint_translation.py`): домен моделей
не зовёт (P-5). Чтение без `by` — для кода платформы: наружу уходит только этот текст.
"""

from __future__ import annotations

import uuid
from typing import Final

from hospitality.modules.feedback.complaint_card import lock_complaint
from hospitality.modules.feedback.models import Complaint, ComplaintSource
from hospitality.modules.feedback.slots import feedback_slot
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Язык персонала — платформенный русский (`ai/translation.py`).
_STAFF_LANGUAGE: Final = "ru"


async def text_to_translate(complaint_id: uuid.UUID) -> str | None:
    """Текст на перевод: у чата — суть, понятая ботом, у формы и оценки — слова гостя.

    None — переводить нечего: записал сотрудник, гость писал по-русски, перевод уже есть или
    тексты стёр срок.
    """
    async with session_scope() as session:
        row = await session.get(Complaint, complaint_id)
        if row is None or row.translation_ru is not None:
            return None
        return _source_text(row)


@feedback_slot()
async def save_translation(complaint_id: uuid.UUID, *, source: str, translation: str) -> bool:
    """Записать перевод текста `source`; гость успел дописать — перевод устарел, False: новые
    слова уже опубликовали своё `complaint.opened`."""
    async with session_scope() as session:
        row = await lock_complaint(session, complaint_id)
        is_current = _source_text(row) == source
        if is_current and translation != source:
            row.translation_ru = translation
    logger.info("complaint_translated", complaint_id=str(complaint_id), is_current=is_current)
    return is_current


def _source_text(row: Complaint) -> str | None:
    if row.source is ComplaintSource.STAFF or row.language == _STAFF_LANGUAGE:
        return None
    if row.source is ComplaintSource.GUEST_CHAT:
        return row.gist or row.text
    return row.text
