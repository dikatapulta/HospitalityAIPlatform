"""«Урок дня» «Наставника» у сотрудника (spec 0114 §6–7, #1617): строка над вкладками и экран.

До трёх вопросов в день по главам, которые менеджер назначил службе; менеджерская сторона —
`mentor_lesson_results.py`, действия — `mentor_lesson_api.py`, ход на экране —
`static/mentor_lesson.js` поверх чата `static/mentor_chat.js`.

«Сегодня» — местная дата отеля. Состав дня фиксирует первое же его чтение, поэтому число
вопросов в строке над вкладками до конца дня не меняется. На экране — реплики сегодняшнего
урока, прошлые — свёрнуты под ними: они хранятся 90 дней, и сотрудник видит всё, что хранится.
"""

from __future__ import annotations

from datetime import date, datetime, time, tzinfo
from typing import Any, Final

from hospitality.ai.mentor.common import MAX_MESSAGE_CHARS, taught_language
from hospitality.ai.mentor.lesson import LessonStep
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.staff_portal import mentor_language, mentor_translation, mentor_words

# Тексты — spec 0114 §7, запись founder-review PR экрана (#1617); экран урока и уведомление — на
# языке занятия, `mentor_words.LESSON` (spec 0116 §5–6), вкладка и строка над ней — по-русски.
TAB_TITLE: Final = mentor_words.LESSON[mentor_words.RU]["title"]
BANNER: Final = "Урок дня — {questions}, {minutes}"
BANNER_LEFT: Final = "Урок дня — {left}"
START: Final = mentor_words.LESSON[mentor_words.RU]["start"]
CONTINUE: Final = mentor_words.LESSON[mentor_words.RU]["continue"]
# Что подставляет static/mentor_lesson.js: поля — события `step` (`ai/mentor/lesson.LessonStep`).
_SCREEN_KEYS: Final = ("label", "rule", "source", "ungraded")


def switched_on(config: TenantConfig | None) -> bool:
    """Урок у отеля: включены раздел «Наставник» и сам урок."""
    return config is not None and config.mentor_enabled and config.mentor_lesson_enabled


def hotel_today(config: TenantConfig) -> date:
    return utc_now().astimezone(config.tzinfo).date()


async def today_lesson(staff: StaffContext, config: TenantConfig) -> mentor_api.LessonRead | None:
    """Урок сотрудника на сегодня; урок у отеля выключен — `None`."""
    if not switched_on(config):
        return None
    return await mentor_api.open_lesson(
        staff.user_id, service_keys=staff.service_keys, today=hotel_today(config)
    )


def banner(lesson: mentor_api.LessonRead | None, href: str) -> dict[str, str] | None:
    """Строка над вкладками, пока урок не пройден; пройден, пуст или выключен — строки нет."""
    if lesson is None or lesson.current is None:
        return None
    total = len(lesson.articles)
    left = _left(lesson)
    if left < total:
        text = BANNER_LEFT.format(left=mentor_words.questions_left(left))
        return {"text": text, "link": CONTINUE, "href": href}
    text = BANNER.format(
        questions=mentor_words.questions(total), minutes=mentor_words.lesson_minutes(total)
    )
    return {"text": text, "link": START, "href": href}


def push_body(
    lesson: mentor_api.LessonRead, language: mentor_api.LearnerLanguage = mentor_words.RU
) -> str:
    """Слова уведомления о непройденном уроке: начатый — сколько вопросов осталось."""
    words = mentor_words.LESSON[language]
    total = len(lesson.articles)
    left = _left(lesson)
    if left < total:
        text = words["push_left"].format(left=mentor_words.questions_left(left, language))
        return text[0].upper() + text[1:]
    return words["push"].format(**_size(total, language))


def _left(lesson: mentor_api.LessonRead) -> int:
    return sum(1 for article in lesson.articles if not article.answered)


def _size(total: int, language: mentor_api.LearnerLanguage) -> dict[str, str]:
    return {
        "questions": mentor_words.questions(total, language),
        "minutes": mentor_words.lesson_minutes(total, language),
    }


async def lesson_context(
    staff: StaffContext,
    config: TenantConfig,
    lesson: mentor_api.LessonRead,
    codex_href: str,
    chosen: mentor_api.LearnerLanguage,
) -> dict[str, Any]:
    """Экран урока: где сотрудник остановился, открытый вопрос с его правилом и реплики.

    Слова — на языке занятия `chosen`, открытый вопрос — на том, на котором задан.
    """
    words = mentor_words.LESSON[chosen]
    conversation = await mentor_api.get_conversation(
        staff.user_id, mentor_api.ConversationMode.LESSON
    )
    entry = lesson.current
    step = await _open_step(lesson, conversation, config, chosen)
    messages = await _messages(conversation, codex_href, config, words["question_label"])
    today, past = _split(messages, lesson.lesson_on, config.tzinfo, question_open=step is not None)
    total = len(lesson.articles)
    started = any(article.answered for article in lesson.articles)
    return {
        "mode": mentor_api.ConversationMode.LESSON.value,
        "max_chars": MAX_MESSAGE_CHARS,
        "words": words,
        "cut_text": words["cut"],
        "unavailable_text": words["unavailable"],
        "not_translated": mentor_language.note_text(chosen),
        "quiz_open": step is not None,
        "messages": today,
        "past": past,
        "hello": (
            words["hello"].format(**_size(total, chosen))
            if total
            else words["nothing_today" if lesson.assigned else "not_assigned"]
        ),
        "start_button": words["continue" if started else "start"],
        "completed": lesson.completed,
        "lesson_state": {
            "texts": {key: words[key] for key in _SCREEN_KEYS},
            "step": step.model_dump(mode="json", exclude={"type"}) if step else None,
            "waiting": entry is not None,
        },
    }


async def _open_step(
    lesson: mentor_api.LessonRead,
    conversation: mentor_api.ConversationRead | None,
    config: TenantConfig,
    chosen: mentor_api.LearnerLanguage,
) -> LessonStep | None:
    """Открытый вопрос урока. Вопрос прошлого дня о другой статье — не о том, что спросит
    сегодняшний урок; казахский, чей перевод потерял отметку или у отеля выключен, — снят."""
    entry = lesson.current
    if entry is None or conversation is None or conversation.quiz_article_number != entry.number:
        return None
    article = await mentor_api.lesson_article(entry)
    if article is None:
        return None
    asked = conversation.quiz_language
    if asked is mentor_words.KK and (
        not mentor_translation.kazakh_on(config)
        or await taught_language(article, asked) is not asked
    ):
        return None
    untranslated = asked is mentor_words.RU and await mentor_language.not_translated(
        article, chosen
    )
    return LessonStep.of(lesson, entry, article, language=asked, untranslated=untranslated)


async def _messages(
    conversation: mentor_api.ConversationRead | None,
    codex_href: str,
    config: TenantConfig,
    question_label: str,
) -> list[dict[str, Any]]:
    """Реплики диалога; под разбором — его статья, пока нумерация та же.

    Разбор старше нынешней редакции статью не называет: номер мог достаться другой (§5).
    """
    if conversation is None:
        return []
    uploaded_at = await mentor_api.codex_uploaded_at()
    cited = sorted({number for m in conversation.messages for number in m.cited_articles})
    articles = await mentor_api.get_articles(cited)
    approval = await mentor_api.codex_approval()
    translated = await mentor_language.translated_sources(conversation.messages, articles, config)
    return [
        {
            "role": "user" if m.role is mentor_api.MessageRole.USER else "bot",
            "text": m.text,
            "created_at": m.created_at,
            "label": (
                question_label
                if m.role is mentor_api.MessageRole.ASSISTANT and not m.cited_articles
                else None
            ),
            "sources": [
                mentor_language.source_view(
                    m,
                    articles[number],
                    codex_href=codex_href,
                    approval=approval,
                    translated=translated,
                )
                for number in m.cited_articles
                if number in articles and uploaded_at is not None and m.created_at >= uploaded_at
            ],
        }
        for m in conversation.messages
    ]


def _split(
    messages: list[dict[str, Any]], today: date, zone: tzinfo, *, question_open: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """`(сегодняшние, прошлые)`; открытый вопрос — последняя реплика — на экране всегда, даже
    заданный до полуночи."""
    midnight = datetime.combine(today, time.min, tzinfo=zone)
    first = next(
        (index for index, m in enumerate(messages) if m["created_at"] >= midnight), len(messages)
    )
    if question_open:
        first = min(first, len(messages) - 1)
    return messages[first:], messages[:first]
