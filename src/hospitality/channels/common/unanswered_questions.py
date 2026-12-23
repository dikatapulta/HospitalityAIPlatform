"""Вопрос гостя без ответа в справочнике — запись строки (spec 0036 §6).

Канон — сосед `events.py`: факт целиком живёт в одном файле, а не размазан
между `store.py` и потребителем. Отличий два. Первое — по делу: у эскалации
факт двусоставный (событие в outbox + строка), поэтому обе половины пишутся
одной транзакцией; здесь события нет — человека звать не нужно (эскалацией это
не является, spec 0022), нужна только строка для страницы «Справочник отеля».
Второе — как у эскалации: рядом с записью лежит и чтение
(`list_unanswered_questions` — канон `count_escalations`), потому что оба
обращения к таблице обязаны меняться вместе.

В `store.py` запись не уехала по R-3: тот файл уже на границе ~400 строк.

Выключатель `ENABLE_UNANSWERED_QUESTIONS` (#1161) — `recording_enabled()`, одна проверка
на запись строки, блок «Справочника отеля» и строку листа «Отчёт» (канон
`staff_portal/conversations.section_enabled`). Проверка записи стоит в самой
`record_unanswered_question`, а не у вызывающего: таблицу пишет только она, и выключенная
функция не оставит строки ни одним путём.

Пишет строку КАНАЛ (`channels/common/guest_turn.py`) по полю исхода
`OrchestratorTurn.unanswered_question`, буква в букву как `escalation`: таблица
лежит здесь, рядом с `conversation_escalations` — своим близнецом по смыслу и по
запросу со страницы кабинета. Машинной проверки у этой границы нет: направление
`ai → channels` контрактом импорт-линтера сегодня не закрыто (в контракте слоёв
`pyproject.toml` `ai`, `channels` и `staff_portal` перечислены через «:», то есть
как сиблинги с разрешёнными взаимными импортами). Держит канон, а не линтер.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select

from hospitality.channels.common.models import UnansweredQuestion
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


def recording_enabled() -> bool:
    """`ENABLE_UNANSWERED_QUESTIONS` (#1161): пишутся ли строки и видны ли они в кабинете."""
    return get_settings().enable_unanswered_questions


async def record_unanswered_question(conversation_id: uuid.UUID, question: str) -> None:
    """Записать один вопрос без ответа (внутри `tenant_context`, P-4).

    Выключатель выключен — строки нет: на этапе «Консультации» сообщения гостей персоналу
    не передаются (договор с отелем, п. 1.2; #1161), а пересказ вопроса — того же класса.

    Своя транзакция на вызов — канон `store.py`: бизнес-записи, с которой её
    нужно было бы связать одним коммитом, здесь нет (в отличие от эскалации, где
    строка и событие обязаны коммититься вместе).

    Идемпотентность (P-8) своего ключа не требует: повторную доставку того же
    сообщения гостя отсекает выше по потоку уникальность
    `messages.idempotency_key`, а два РАЗНЫХ хода с одним и тем же вопросом —
    это две строки намеренно: повтор и есть сигнал частоты (§10 спеки).

    Текст вопроса в лог не пишется — это текст гостя (`docs/PII_REGISTRY.md`).
    """
    if not recording_enabled():
        logger.info("unanswered_question_not_recorded", conversation_id=str(conversation_id))
        return
    async with session_scope() as session:
        session.add(UnansweredQuestion(conversation_id=conversation_id, question=question))
    logger.info("unanswered_question_recorded", conversation_id=str(conversation_id))


@dataclass(frozen=True)
class RecentUnansweredQuestion:
    """Строка раздела «Гости спрашивали, а ответа не было» (spec 0036 §7 п. 3)."""

    question: str
    created_at: datetime


async def list_unanswered_questions(
    *, created_after: datetime, limit: int
) -> list[RecentUnansweredQuestion]:
    """Вопросы текущего тенанта не старше `created_after`, новые сверху, не больше `limit`.

    Окно и предел приходят от страницы — модуль про них не знает (канон
    `count_escalations`). Вызывается внутри `tenant_context`; чужие вопросы
    отсекает RLS (P-4).
    """
    async with session_scope() as session:
        rows = await session.execute(
            select(UnansweredQuestion.question, UnansweredQuestion.created_at)
            .where(UnansweredQuestion.created_at >= created_after)
            .order_by(UnansweredQuestion.created_at.desc(), UnansweredQuestion.id)
            .limit(limit)
        )
        return [
            RecentUnansweredQuestion(question=question, created_at=created_at)
            for question, created_at in rows.all()
        ]


async def count_unanswered_questions(*, created_after: datetime, created_before: datetime) -> int:
    """Сколько вопросов без ответа записано у текущего тенанта в окне
    `[created_after, created_before)` — число листа «Отчёт» (spec 0083 §2.3).

    Окно приходит от страницы (канон `count_escalations`). Строки старше срока
    гостевых текстов удалены ретеншном (`retention.py`): про старое окно число
    занижено, и прочерк вместо него ставит показывающая сторона.
    """
    async with session_scope() as session:
        total = await session.scalar(
            select(func.count())
            .select_from(UnansweredQuestion)
            .where(
                UnansweredQuestion.created_at >= created_after,
                UnansweredQuestion.created_at < created_before,
            )
        )
    return total or 0


async def first_unanswered_question_at() -> datetime | None:
    """Время самой ранней живой строки текущего тенанта; строк нет — `None`.

    Нужна листу «Отчёт» (#1171): до первой строки выключатель мог быть выключен, и ноль
    за такое окно ложный — показывающая сторона ставит прочерк.
    """
    async with session_scope() as session:
        return await session.scalar(select(func.min(UnansweredQuestion.created_at)))
