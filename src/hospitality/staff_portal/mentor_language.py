"""Язык занятия «Наставника» у сотрудника (spec 0116 §5; issue #1619): переключатель «Русский ·
Қазақша» и то, на каком языке показаны статьи.

Переключатель — на «Тренировке», «Уроке дня» и «Кодексе», когда у отеля включён флаг
`TenantConfig.mentor_kazakh_enabled` и в кодексе есть хоть один проверенный перевод. Выбор
хранит модуль `mentor` за сотрудником; менеджер его не видит. Казахский текст статьи виден
сотруднику только с отметкой «Перевод проверен» — иначе русский с пометкой. Действие —
`mentor_language_api.py`, скрипт — `static/mentor_language.js`, слова — `mentor_words.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from hospitality.ai.mentor.common import taught_language
from hospitality.ai.mentor.grades import verdict_language
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import mentor_words
from hospitality.staff_portal.mentor_translation import kazakh_on
from hospitality.staff_portal.mentor_words import KK, RU

LANGUAGE_TABS: Final = frozenset({"quiz", "lesson", "codex"})


@dataclass(frozen=True)
class LessonLanguage:
    """`chosen` — действующий язык занятия; `offered` — показывать ли переключатель."""

    chosen: mentor_api.LearnerLanguage
    offered: bool


# Вкладки, у которых казахского нет: «Спросить», «Экзамен», итоги (spec 0116, «Не входит»).
RUSSIAN_ONLY: Final = LessonLanguage(chosen=RU, offered=False)


async def lesson_language(user_id: uuid.UUID, config: TenantConfig) -> LessonLanguage:
    """Флаг выключен или проверенных переводов нет — русский, что бы сотрудник ни выбрал раньше."""
    if not kazakh_on(config) or not await mentor_api.has_translated_articles():
        return RUSSIAN_ONLY
    return LessonLanguage(chosen=await mentor_api.learner_language(user_id), offered=True)


def page_context(staff: StaffContext, language: LessonLanguage) -> dict[str, Any]:
    """Язык слов экрана и переключатель; выбирать нечего — переключателя нет."""
    chosen = language.chosen
    return {
        "language": chosen.value,
        "language_switch": (
            {
                "endpoint": f"/staff/{staff.tenant_slug}/api/mentor/language",
                "options": [
                    {"key": key.value, "name": name, "on": key is chosen}
                    for key, name in mentor_words.LANGUAGE_NAMES.items()
                ],
                "words": mentor_words.SWITCH[chosen],
            }
            if language.offered
            else None
        ),
    }


async def not_translated(
    article: mentor_api.CodexArticleRead, chosen: mentor_api.LearnerLanguage
) -> bool:
    """Нужна ли над русским вопросом пометка: выбран казахский, глава утверждена, а проверенного
    перевода нет. Вопрос, заданный по-русски до смены языка, пометки не получает."""
    if chosen is RU or await taught_language(article, chosen) is chosen:
        return False
    return (await mentor_api.codex_approval()).approves(article.chapter_number)


def note_text(chosen: mentor_api.LearnerLanguage) -> str | None:
    """Пометка для скрипта страницы; при русском её не бывает."""
    return mentor_words.NOT_TRANSLATED if chosen is KK else None


async def question_not_translated(
    question: mentor_api.QuizQuestion | None, chosen: mentor_api.LearnerLanguage
) -> bool:
    """`not_translated` для открытого вопроса «Тренировки»; казахский пометки не требует."""
    if question is None or question.language is not RU or chosen is RU:
        return False
    article = (await mentor_api.get_articles([question.article_number])).get(
        question.article_number
    )
    return article is not None and await not_translated(article, chosen)


async def open_question(user_id: uuid.UUID, config: TenantConfig) -> mentor_api.QuizQuestion | None:
    """Открытый вопрос «Тренировки», на который ещё можно ответить: казахский — пока перевод
    проверен (`open_quiz_question`) и казахский у отеля включён."""
    question = await mentor_api.open_quiz_question(user_id)
    if question is not None and question.language is KK and not kazakh_on(config):
        return None
    return question


async def translated_sources(
    messages: Sequence[mentor_api.MentorMessageRead],
    articles: Mapping[str, mentor_api.CodexArticleRead],
    config: TenantConfig,
) -> frozenset[str]:
    """Статьи под разборами ленты, которые можно назвать по-казахски; казахских разборов нет —
    лишнего запроса тоже."""
    if not kazakh_on(config) or not any(verdict_language(m.text) is KK for m in messages):
        return frozenset()
    return await mentor_api.translated_articles(list(articles.values()))


def source_view(
    message: mentor_api.MentorMessageRead,
    article: mentor_api.CodexArticleRead,
    *,
    codex_href: str,
    approval: mentor_api.CodexApproval,
    translated: frozenset[str],
) -> dict[str, Any]:
    """Статья под ответом в ленте — на языке разбора, пока её перевод проверен."""
    kazakh = verdict_language(message.text) is KK and article.number in translated
    language = KK if kazakh else RU
    return {
        "number": article.number,
        "label": mentor_api.article_label(article.number, language),
        "title": article.text_in(language).title,
        "language": language.value,
        "href": f"{codex_href}#{article.anchor}",
        "unapproved": approval.marks(article.chapter_number),
    }


async def codex_context(
    codex: mentor_api.Codex | None, chosen: mentor_api.LearnerLanguage
) -> dict[str, Any]:
    """«Кодекс» при выборе «Қазақша»: у каких статей казахский текст, у каких — пометка."""
    if codex is None or chosen is RU:
        return {"kk_articles": frozenset(), "not_translated": None}
    states = await mentor_api.article_translations(codex)
    checked = mentor_api.TranslationState.CHECKED
    return {
        "kk_articles": frozenset(row.number for row in states if row.state is checked),
        "not_translated": mentor_words.NOT_TRANSLATED_CODEX,
    }
