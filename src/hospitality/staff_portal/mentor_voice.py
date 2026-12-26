"""Голос «Наставника» в кабинете (spec 0110 §3.2, §5, §7; ADR-035; issue #1615).

«Тренировка»: «Ответить голосом» кладёт распознанный текст в поле ответа, «Прослушать»
читает вопрос и разбор; «Кодекс»: «Прослушать» у статьи. Ход, оценки и итоги — прежние:
голос только ввод и вывод, своих таблиц у него нет, звук не хранится. Здесь — кому голос
открыт, что именно звучит и тексты; эндпоинты — `mentor_voice_api.py`, экран —
`static/mentor_voice.js`.

Голос открыт, когда у отеля включены раздел и флаг `TenantConfig.mentor_voice_enabled`, а у
сотрудника есть отметка согласия `voice` (пункт 5 бланка) сверх отметки «Наставника».
Учит он только по утверждённым главам (`CodexApproval.approves`): по остальным кнопок нет,
а запрос мимо экрана — 409 ERR-MENTOR-008. Звучит только то, что показал сервер, — открытый
вопрос, последний разбор, статья по номеру; текста клиента озвучка не принимает.
"""

from __future__ import annotations

import enum
import re
import uuid
from typing import Any, Final

from hospitality.ai.mentor.grades import verdict_language
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.ports.speech import MAX_AUDIO_SECONDS
from hospitality.staff_portal import ai_consent
from hospitality.staff_portal.ai_consent import AiSection

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_MENTOR_NOTHING_TO_SPEAK: Final = "ERR-MENTOR-008"

VOICE_TABS: Final = frozenset({"quiz", "codex"})

# Знаков в одном куске озвучки: около 40 секунд чтения. Предел порта — 3000 знаков
# (`MAX_SYNTHESIS_CHARS`), но статью одним куском телефон ждал бы десятки секунд.
PART_MAX_CHARS: Final = 600

# Надписи — spec 0110 §7; draft, limit, no_microphone, loading, recording, recognizing и
# listen_unavailable — варианты окна (docs/founder-review, #1615).
NOTICE: Final = "Говорит ИИ, голос синтезирован."
TEXTS: Final = {
    "answer": "Ответить голосом",
    "stop": "Стоп",
    "listen": "Прослушать",
    "notice": f"{NOTICE} Ваш голос превращается в текст и сразу стирается.",
    "recording": "Слушаю. Закончили — нажмите «Стоп».",
    "recognizing": "Превращаю голос в текст…",
    "check": "Проверьте, верно ли записано, поправьте и нажмите «Проверить».",
    "not_heard": "Не расслышал. Скажите ещё раз или напишите ответ.",
    "unavailable": "Голос сейчас недоступен — ответьте текстом.",
    "listen_unavailable": "Голос сейчас недоступен.",
    "limit": "На сегодня голосовых ответов больше нет — ответьте текстом.",
    "no_microphone": (
        "Нет доступа к микрофону. Разрешите его в настройках браузера или ответьте текстом."
    ),
    "draft": "Глава этого вопроса ещё не утверждена — ответьте текстом.",
    "loading": "Готовлю озвучку…",
}
CHECK_BUTTON: Final = "Проверить"

SPOKEN_QUESTION: Final = "Вопрос по статье {number}, «{title}».\n{question}"
SPOKEN_VERDICT: Final = "{verdict}\nИсточник — статья {number}, {source}."
SPOKEN_ARTICLE: Final = "Статья {number}, «{title}».\n{body}\nИсточник — {source}."

# Разметка ответа модели, которую экран рисует (`mentor_chat.js`), а голос читать не должен.
_CITATION = re.compile(r"\[Статья (\d+(?:-\d+)?)\]")
_LINE_MARK = re.compile(r"^(?:#{1,4}|[-*•])\s+", re.MULTILINE)
_GRADE = re.compile(r"^\s*Оценка:?\s*(частично верно|неверно|верно)\.?\s*", re.IGNORECASE)
# Конец строки или предложения; «1. » — номер пункта, а не конец.
_BOUNDARY = re.compile(r"\n|(?<=[^\d\s][.!?…])\s")


class VoiceTarget(enum.StrEnum):
    """Что прослушать — ссылка на показанное сервером, а не сам текст."""

    QUESTION = "question"
    VERDICT = "verdict"
    ARTICLE = "article"


def switched_on(config: TenantConfig | None) -> bool:
    """Голос у отеля: включены раздел «Наставник» и сам голос."""
    return config is not None and config.mentor_enabled and config.mentor_voice_enabled


def open_for(staff: StaffContext, config: TenantConfig | None) -> bool:
    """Кнопки голоса этому сотруднику: голос у отеля и отметка `voice` («Наставника»
    проверил `mentor.require_section`)."""
    return switched_on(config) and ai_consent.has(staff, AiSection.MENTOR_VOICE)


async def page_context(
    staff: StaffContext, config: TenantConfig, tab: str, language: mentor_api.LearnerLanguage
) -> dict[str, Any]:
    """Состояние для `static/mentor_voice.js` на «Тренировке» и «Кодексе»; голоса нет — пусто.

    `shown` — что сейчас открыто в «Тренировке»: вопрос или последний разбор, и утверждена ли
    глава его статьи. Отвечает ли сервис речи, страница узнаёт сама (`GET …/voice`): проверка
    при лежащем сервисе ждала бы секунды и держала бы всю страницу.

    Выбран казахский — кнопок нет: русский голос читал бы казахский текст (spec 0116 §7; голос и
    распознавание по-казахски — PR 3 той спеки).
    """
    if language is not mentor_api.LearnerLanguage.RU:
        return {}
    if tab not in VOICE_TABS or not open_for(staff, config):
        return {}
    state: dict[str, Any] = {
        "api": f"/staff/{staff.tenant_slug}/api/mentor/voice",
        "texts": TEXTS,
        "max_seconds": MAX_AUDIO_SECONDS,
        "shown": await _shown(staff.user_id) if tab == "quiz" else None,
    }
    return {
        "voice": state,
        "voice_notice": NOTICE if tab == "codex" else TEXTS["notice"],
        "check_button": CHECK_BUTTON,
    }


async def _shown(user_id: uuid.UUID) -> dict[str, Any] | None:
    conversation = await mentor_api.get_conversation(user_id, mentor_api.ConversationMode.QUIZ)
    if conversation is None:
        return None
    if conversation.quiz_question is not None:
        if conversation.quiz_language is not mentor_api.LearnerLanguage.RU:
            return None
        target, number = VoiceTarget.QUESTION, conversation.quiz_article_number
    else:
        # Проверка могла оборваться: разбор — только последняя реплика, а не прошлый.
        last = conversation.messages[-1].cited_articles if conversation.messages else []
        if last and _kazakh(conversation.messages[-1].text):
            return None
        target, number = VoiceTarget.VERDICT, last[0] if last else None
    if number is None:
        return None
    article = (await mentor_api.get_articles([number])).get(number)
    approved = article is not None and await _approved(article)
    return {"target": target.value, "approved": approved}


def _verdict(conversation: mentor_api.ConversationRead) -> tuple[str | None, str]:
    """`(номер статьи, текст)` последнего разбора; разбор — ответ наставника со статьёй."""
    for message in reversed(conversation.messages):
        if message.role is mentor_api.MessageRole.ASSISTANT and message.cited_articles:
            return message.cited_articles[0], message.text
    return None, ""


def _kazakh(verdict: str) -> bool:
    return verdict_language(verdict) is mentor_api.LearnerLanguage.KK


async def _approved(article: mentor_api.CodexArticleRead) -> bool:
    return (await mentor_api.codex_approval()).approves(article.chapter_number)


async def _spoken_article(number: str | None) -> mentor_api.CodexArticleRead:
    """Статья утверждённой главы; иначе озвучивать нечего — 409 ERR-MENTOR-008."""
    article = (await mentor_api.get_articles([number])).get(number) if number else None
    if article is None or not await _approved(article):
        raise nothing_to_speak()
    return article


def nothing_to_speak() -> AppError:
    return AppError(
        code=ERR_MENTOR_NOTHING_TO_SPEAK,
        message="Nothing to speak: no such question, verdict or article in an approved chapter",
        status_code=409,
    )


async def require_voiced_question(user_id: uuid.UUID) -> None:
    """Голосом отвечают только на открытый вопрос (ERR-MENTOR-003) утверждённой главы."""
    await _spoken_article((await _russian_question(user_id)).article_number)


async def _russian_question(user_id: uuid.UUID) -> mentor_api.QuizQuestion:
    """Открытый вопрос, если он по-русски: казахский — только текстом (spec 0116 §7)."""
    question = await mentor_api.active_quiz_question(user_id)
    if question.language is not mentor_api.LearnerLanguage.RU:
        raise nothing_to_speak()
    return question


async def spoken_parts(
    user_id: uuid.UUID, target: VoiceTarget, article_number: str | None
) -> list[str]:
    """Куски озвучки: вопрос — со статьёй, разбор — с источником, статья — дословно (§4, §5)."""
    if target is VoiceTarget.ARTICLE:
        article = await _spoken_article(article_number)
        return split_parts(
            SPOKEN_ARTICLE.format(
                number=article.number,
                title=article.title,
                body=article.body,
                source=article.source.rstrip("."),
            )
        )
    if target is VoiceTarget.QUESTION:
        question = await _russian_question(user_id)
        article = await _spoken_article(question.article_number)
        return split_parts(
            SPOKEN_QUESTION.format(
                number=article.number, title=article.title, question=plain(question.text)
            )
        )
    conversation = await mentor_api.get_conversation(user_id, mentor_api.ConversationMode.QUIZ)
    cited, verdict = _verdict(conversation) if conversation else (None, "")
    if _kazakh(verdict):
        raise nothing_to_speak()
    article = await _spoken_article(cited)
    return split_parts(
        SPOKEN_VERDICT.format(
            verdict=_grade_aloud(plain(verdict)),
            number=article.number,
            source=article.source.rstrip("."),
        )
    )


def plain(text: str) -> str:
    """Текст модели без разметки: «[Статья 30]» — «статья 30», без звёздочек и маркеров."""
    return _LINE_MARK.sub("", _CITATION.sub(r"статья \1", text.replace("**", ""))).strip()


def _grade_aloud(verdict: str) -> str:
    """«Оценка: частично верно» — «Частично верно.», как цветная метка на экране."""
    return _GRADE.sub(lambda match: f"{match.group(1).capitalize()}. ", verdict, count=1)


def split_parts(text: str) -> list[str]:
    """Куски до `PART_MAX_CHARS` знаков по концам предложений; текст не меняется."""
    parts: list[str] = []
    rest = text.strip()
    while len(rest) > PART_MAX_CHARS:
        window = rest[:PART_MAX_CHARS]
        ends = [match.start() for match in _BOUNDARY.finditer(window)]
        cut = ends[-1] if ends else window.rfind(" ")
        cut = cut if cut > 0 else PART_MAX_CHARS
        parts.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    return [*parts, rest]
