"""«Урок дня»: сверка расписания с новой редакцией кодекса (spec 0114 §5) и срок хранения дней.

Оба шага идут в чужой транзакции: сверка — в загрузке кодекса (`service.replace_codex`),
удаление старых дней — в проходе ретеншна модуля (`dialogs.delete_expired_mentor_texts`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final, NamedTuple, cast

from sqlalchemy import delete, insert, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.lesson_models import (
    LessonStep,
    MentorLessonDay,
    MentorLessonItem,
)
from hospitality.modules.mentor.lesson_schedule import article_digest
from hospitality.modules.mentor.models import (
    ConversationMode,
    MentorCodexArticle,
    MentorConversation,
)
from hospitality.modules.mentor.schemas import CodexArticleDraft
from hospitality.platform.config import load_tenant_config
from hospitality.shared.db import utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Состав прошлых уроков нужен только сводке менеджера за неделю (§9) — запас до месяца.
LESSON_DAYS_KEPT: Final = 30

# Урок не пройден — в составе осталась статья без ответа (`@>` ищет её по одному полю).
UNFINISHED: Final = MentorLessonDay.articles.contains([{"answered": False}])


class EditionArticle(NamedTuple):
    number: str
    title: str
    digest: str


@dataclass(frozen=True)
class EditionChange:
    """Что новая редакция сделала со статьями прежней — по их прежним номерам.

    Номера, которых здесь нет, из кодекса ушли. Две статьи под один новый номер не попадают:
    перенос требует, чтобы отпечаток был единственным в обеих редакциях, а «переписана» —
    чтобы новый текст не был переехавшей статьёй.
    """

    kept: frozenset[str]
    moved: Mapping[str, str]  # прежний номер → новый
    rewritten: Mapping[str, str]  # номер → новый отпечаток


def compare_editions(old: Sequence[EditionArticle], new: Sequence[EditionArticle]) -> EditionChange:
    """Правила §5 пп. 1–4 для каждой статьи прежней редакции."""
    by_number = {article.number: article for article in new}
    new_number = {article.digest: article.number for article in new}
    in_old = Counter(article.digest for article in old)
    in_new = Counter(article.digest for article in new)
    kept: set[str] = set()
    moved: dict[str, str] = {}
    rewritten: dict[str, str] = {}
    for article in old:
        same_number = by_number.get(article.number)
        if same_number is not None and same_number.digest == article.digest:
            kept.add(article.number)
        elif in_old[article.digest] == 1 and in_new[article.digest] == 1:
            moved[article.number] = new_number[article.digest]
        elif (
            same_number is not None
            and same_number.title == article.title
            and same_number.digest not in in_old
        ):
            rewritten[article.number] = same_number.digest
    return EditionChange(frozenset(kept), moved, rewritten)


async def sync_lessons(session: AsyncSession, drafts: Sequence[CodexArticleDraft]) -> None:
    """Перенести расписание на новую редакцию (§5): зовётся до замены статей, как
    `drop_stale_flags`, — название статьи прежней редакции есть только в ней самой.

    Непройденный урок сегодняшнего дня сбрасывается и соберётся заново; пройденный остаётся:
    второй урок и второе напоминание за день сотруднику не нужны. Открытые вопросы урока
    снимаются: они о прежнем тексте, а проверили бы ответ по новому. Уроков у отеля не было —
    конфиг (часовой пояс) не читается.
    """
    learned = set(await session.scalars(select(MentorLessonItem.article_number).distinct()))
    unfinished = await session.scalar(select(MentorLessonDay.id).where(UNFINISHED).limit(1))
    if not learned and unfinished is None:
        return
    config = await load_tenant_config(session, current_tenant_id())
    today = utc_now().astimezone(config.tzinfo).date()
    await session.execute(
        delete(MentorLessonDay).where(MentorLessonDay.lesson_on >= today, UNFINISHED)
    )
    await session.execute(
        update(MentorConversation)
        .where(MentorConversation.mode == ConversationMode.LESSON)
        .values(quiz_article_number=None, quiz_question=None)
    )
    old = [
        EditionArticle(number, title, article_digest(title, body, source))
        for number, title, body, source in await session.execute(
            select(
                MentorCodexArticle.number,
                MentorCodexArticle.title,
                MentorCodexArticle.body,
                MentorCodexArticle.source,
            )
        )
    ]
    new = [
        EditionArticle(d.number, d.title, article_digest(d.title, d.body, d.source)) for d in drafts
    ]
    change = compare_editions(old, new)
    gone = learned - change.kept - change.moved.keys() - change.rewritten.keys()
    if gone:
        await session.execute(
            delete(MentorLessonItem).where(MentorLessonItem.article_number.in_(gone))
        )
    rewritten = learned & change.rewritten.keys()
    for number in rewritten:
        await session.execute(
            update(MentorLessonItem)
            .where(MentorLessonItem.article_number == number)
            .values(
                article_digest=change.rewritten[number],
                step=LessonStep.NEW,
                correct_streak=0,
                due_on=today,
                last_grade=None,  # оценка была за прежний текст
            )
        )
    moved = learned & change.moved.keys()
    if moved:
        await _renumber(session, {number: change.moved[number] for number in moved})
    logger.info(
        "mentor_lesson_schedule_synced",
        moved=len(moved),
        rewritten=len(rewritten),
        dropped=len(gone),
    )


async def _renumber(session: AsyncSession, numbers: Mapping[str, str]) -> None:
    """Сменить номера разом: две статьи, обменявшиеся номерами, при правке по одной строке
    упёрлись бы в уникальность и сорвали загрузку кодекса."""
    moved = MentorLessonItem.article_number.in_(numbers)
    rows = (
        (await session.execute(select(*MentorLessonItem.__table__.columns).where(moved)))
        .mappings()
        .all()
    )
    await session.execute(delete(MentorLessonItem).where(moved))
    await session.execute(
        insert(MentorLessonItem),
        [{**row, "article_number": numbers[row["article_number"]]} for row in rows],
    )


async def delete_expired_lesson_days(session: AsyncSession) -> int:
    """Удалить дни уроков старше `LESSON_DAYS_KEPT` дней (§10); число строк. Идемпотентна."""
    last_kept = utc_now().date() - timedelta(days=LESSON_DAYS_KEPT)
    result = await session.execute(
        delete(MentorLessonDay).where(MentorLessonDay.lesson_on < last_kept)
    )
    return cast("CursorResult[Any]", result).rowcount or 0
