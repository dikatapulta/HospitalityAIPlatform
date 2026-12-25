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

from hospitality.ai.mentor.common import MAX_MESSAGE_CHARS
from hospitality.ai.mentor.lesson import LessonStep
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.shared.humanize import plural

# Тексты — spec 0114 §7, запись founder-review PR экрана (#1617).
TAB_TITLE: Final = "Урок дня"
BANNER: Final = "Урок дня — {questions}, {minutes}"
BANNER_LEFT: Final = "Урок дня — {left}"
START: Final = "Начать"
CONTINUE: Final = "Продолжить"
# Уведомление на телефон (§8): без названия статьи — экран блокировки видят посторонние.
PUSH_BODY: Final = "{questions} по стандартам отеля, {minutes}"
PUSH_BODY_LEFT: Final = "{left} по стандартам отеля"
HELLO: Final = (
    "{questions} по стандартам отеля, {minutes}. Новое правило сначала показываем, потом "
    "спрашиваем."
)
NOTHING_TODAY: Final = (
    "Сегодня урока нет — всё назначенное повторено. Можно потренироваться в «Тренировке»."
)
NOT_ASSIGNED: Final = "Урок дня вашей службе пока не назначен."
FINISHED: Final = (
    "Урок на сегодня пройден. Ошибки вернутся через пару дней — так правило запоминается."
)
QUESTION_LABEL: Final = "Вопрос урока"
PAST_TITLE: Final = "Прошлые уроки"
CUT_TEXT: Final = "Ответ оборвался — нажмите ещё раз."
NOT_OPEN_TEXT: Final = "Этот вопрос урока уже не открыт — обновите страницу."
# Подставляет static/mentor_lesson.js: поля — события `step` (`ai/mentor/lesson.LessonStep`).
SCREEN_TEXTS: Final = {
    "label": "Вопрос {number} из {total} · Статья {article_number}, «{article_title}»",
    "rule": "Правило",
    "source": "Источник: {source}",
    "ungraded": "Оценка не разобралась — этот вопрос вернётся завтра.",
}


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
        text = BANNER_LEFT.format(left=_left_text(left))
        return {"text": text, "link": CONTINUE, "href": href}
    text = BANNER.format(questions=_questions(total), minutes=_minutes(total))
    return {"text": text, "link": START, "href": href}


def push_body(lesson: mentor_api.LessonRead) -> str:
    """Слова уведомления о непройденном уроке: начатый — сколько вопросов осталось."""
    total = len(lesson.articles)
    left = _left(lesson)
    if left < total:
        return PUSH_BODY_LEFT.format(left=_left_text(left).capitalize())
    return PUSH_BODY.format(questions=_questions(total), minutes=_minutes(total))


def _left(lesson: mentor_api.LessonRead) -> int:
    return sum(1 for article in lesson.articles if not article.answered)


def _left_text(left: int) -> str:
    return f"{plural(left, 'остался', 'осталось', 'осталось')} {_questions(left)}"


def _questions(count: int) -> str:
    return f"{count} {plural(count, 'вопрос', 'вопроса', 'вопросов')}"


def _minutes(count: int) -> str:
    return "около минуты" if count == 1 else "около двух минут"


async def lesson_context(
    staff: StaffContext, config: TenantConfig, lesson: mentor_api.LessonRead, codex_href: str
) -> dict[str, Any]:
    """Экран урока: где сотрудник остановился, открытый вопрос с его правилом и реплики."""
    conversation = await mentor_api.get_conversation(
        staff.user_id, mentor_api.ConversationMode.LESSON
    )
    entry = lesson.current
    step: LessonStep | None = None
    # Вопрос прошлого дня о другой статье — не о том, что спросит сегодняшний урок.
    if entry and conversation and conversation.quiz_article_number == entry.number:
        article = await mentor_api.lesson_article(entry)
        step = LessonStep.of(lesson, entry, article) if article else None
    messages = await _messages(conversation, codex_href)
    today, past = _split(messages, lesson.lesson_on, config.tzinfo, question_open=step is not None)
    total = len(lesson.articles)
    started = any(article.answered for article in lesson.articles)
    return {
        "mode": mentor_api.ConversationMode.LESSON.value,
        "max_chars": MAX_MESSAGE_CHARS,
        "cut_text": CUT_TEXT,
        "quiz_open": step is not None,
        "messages": today,
        "past": past,
        "past_title": PAST_TITLE,
        "hello_title": TAB_TITLE,
        "hello": (
            HELLO.format(questions=_questions(total), minutes=_minutes(total))
            if total
            else (NOTHING_TODAY if lesson.assigned else NOT_ASSIGNED)
        ),
        "start_button": CONTINUE if started else START,
        "completed": lesson.completed,
        "finished_text": FINISHED,
        "lesson_state": {
            "texts": SCREEN_TEXTS,
            "step": step.model_dump(mode="json", exclude={"type"}) if step else None,
            "waiting": entry is not None,
        },
    }


async def _messages(
    conversation: mentor_api.ConversationRead | None, codex_href: str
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
    return [
        {
            "role": "user" if m.role is mentor_api.MessageRole.USER else "bot",
            "text": m.text,
            "created_at": m.created_at,
            "label": (
                QUESTION_LABEL
                if m.role is mentor_api.MessageRole.ASSISTANT and not m.cited_articles
                else None
            ),
            "sources": [
                {
                    "number": articles[number].number,
                    "title": articles[number].title,
                    "href": f"{codex_href}#{articles[number].anchor}",
                    "unapproved": approval.marks(articles[number].chapter_number),
                }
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
