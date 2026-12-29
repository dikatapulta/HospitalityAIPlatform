"""Напоминание об «Уроке дня» на телефон (spec 0114 §8, #1617) — шаг прохода рассылки
(`push_sweep.py`): те же подписанные сотрудники, та же отправка и тот же журнал.

Кого звать: урок у отеля включён, по часам отеля 11:00–20:00, у сотрудника есть отметка
согласия «Наставник» (без неё раздел ему закрыт), сегодня он сам действовал в кабинете —
фоновый опрос оставленной вкладки не в счёт, иначе телефон зазвонил бы в выходной, — и урок
не пройден. Один раз в день: ключ `lesson:{местная дата}` лежит в журнале рассылки до конца
окна, даже если загрузка кодекса собрала урок заново.

Урок читает `mentor_api.open_lesson` — первое чтение дня фиксирует его состав, поэтому число
вопросов в уведомлении и на экране одно. Слова — на языке занятия (spec 0116 §6).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time
from typing import Final

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.staff_logins import staff_acted_since
from hospitality.platform.staff_push import PushMessage
from hospitality.platform.staff_push_journal import PushRecipient
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.staff_portal import mentor_language, mentor_lesson, mentor_words
from hospitality.staff_portal.ai_consent import SECTION_RECIPIENTS, AiSection
from hospitality.staff_portal.mentor import base_path

KEY_PREFIX: Final = "lesson:"
PUSH_TAG: Final = "mentor-lesson"
# Телефон был вне сети дольше — смена, скорее всего, кончилась, а завтра придёт новое.
LESSON_PUSH_TTL_SECONDS: Final = 4 * 3600
# Часы отеля: до 11 — утренняя запарка, после 20 — отдых.
CALL_FROM: Final = time(11)
CALL_UNTIL: Final = time(20)


@dataclass(frozen=True)
class LessonCall:
    """Ключ журнала сотрудника на сегодня; `message` пуст — урок пройден или уже позвали."""

    key: str
    message: PushMessage | None = None


async def lesson_calls(
    recipients: Sequence[PushRecipient],
    announced: Mapping[uuid.UUID, frozenset[str]],
    tenant_id: uuid.UUID,
    tenant_slug: str,
) -> dict[uuid.UUID, LessonCall]:
    """Кого из подписанных сотрудников отеля звать в урок (под `tenant_context` вызывающего).

    С ключом в журнале урок не читается: проход — раз в 15 с, а ответ до завтра не изменится.
    Пройденный урок получает ключ без уведомления — по той же причине.
    """
    config = await _config(tenant_id)
    if config is None or not mentor_lesson.switched_on(config):
        return {}
    now = utc_now().astimezone(config.tzinfo)
    if not CALL_FROM <= now.time() < CALL_UNTIL:
        return {}
    key = f"{KEY_PREFIX}{now.date().isoformat()}"
    calls: dict[uuid.UUID, LessonCall] = {}
    waiting: list[PushRecipient] = []
    for recipient in recipients:
        if key in announced.get(recipient.user_id, frozenset()):
            calls[recipient.user_id] = LessonCall(key)
        elif SECTION_RECIPIENTS[AiSection.MENTOR] in recipient.ai_consents:
            waiting.append(recipient)
    midnight = datetime.combine(now.date(), time.min, tzinfo=config.tzinfo)
    on_shift = await staff_acted_since([recipient.user_id for recipient in waiting], midnight)
    for recipient in waiting:
        if recipient.user_id not in on_shift:
            continue
        lesson = await mentor_api.open_lesson(
            recipient.user_id, service_keys=recipient.audience.service_keys, today=now.date()
        )
        if lesson.completed:
            calls[recipient.user_id] = LessonCall(key)
        elif lesson.current is not None:
            language = await mentor_language.lesson_language(recipient.user_id, config)
            message = _message(lesson, tenant_slug, language.chosen)
            calls[recipient.user_id] = LessonCall(key, message)
    return calls


def kept_calls(announced: Mapping[uuid.UUID, frozenset[str]]) -> dict[uuid.UUID, LessonCall]:
    """Прежние ключи урока: шаг не удался — журнал не забывает, кого сегодня уже звали."""
    return {
        user_id: LessonCall(key)
        for user_id, keys in announced.items()
        for key in keys
        if key.startswith(KEY_PREFIX)
    }


def _message(
    lesson: mentor_api.LessonRead, tenant_slug: str, language: mentor_api.LearnerLanguage
) -> PushMessage:
    return PushMessage(
        title=mentor_words.LESSON[language]["title"],
        body=mentor_lesson.push_body(lesson, language),
        url=f"{base_path(tenant_slug)}/lesson",
        tag=PUSH_TAG,
    )


async def _config(tenant_id: uuid.UUID) -> TenantConfig | None:
    try:
        async with platform_session_scope() as session:
            return await load_tenant_config(session, tenant_id)
    except AppError:
        return None  # отель без конфига — раздела у него нет
