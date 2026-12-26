"""Голос «Наставника» в кабинете (spec 0110 §3.2, §5, §7; ADR-035; issue #1615).

«Тренировка»: «Ответить голосом» кладёт распознанный текст в поле ответа, «Прослушать»
читает вопрос и разбор; «Кодекс»: «Прослушать» у статьи. Ход, оценки и итоги — прежние:
голос только ввод и вывод, своих таблиц у него нет, звук не хранится. Здесь — кому голос
открыт, что именно звучит и на каком языке; эндпоинты — `mentor_voice_api.py`, экран —
`static/mentor_voice.js`, тексты — `mentor_words.VOICE` и `SPOKEN`.

Голос открыт, когда у отеля включены раздел и флаг `TenantConfig.mentor_voice_enabled`, а у
сотрудника есть отметка согласия `voice` (пункт 5 бланка) сверх отметки «Наставника».
Учит он только по утверждённым главам (`CodexApproval.approves`): по остальным кнопок нет,
а запрос мимо экрана — 409 ERR-MENTOR-008. Звучит только то, что показал сервер, — открытый
вопрос, последний разбор, статья по номеру; текста клиента озвучка не принимает.

Язык (spec 0116 §7; issue #1619): распознаём на языке занятия, который выбрал сотрудник, а
озвучиваем на языке текста — русскую статью посреди казахского занятия читает русский голос.
Казахский текст звучит, только пока перевод статьи проверен и казахский у отеля включён. Есть
ли голос языка, знает сервис речи (`SpeechPort.voices`): нет — «Прослушать» скрыто.
"""

from __future__ import annotations

import enum
import re
import uuid
from dataclasses import dataclass
from typing import Any, Final

from hospitality.ai.mentor.common import require_kazakh_on, taught_language
from hospitality.ai.mentor.grades import verdict_language
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.ports.speech import MAX_AUDIO_SECONDS, SpeechLanguage
from hospitality.staff_portal import ai_consent, mentor_language, mentor_words
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.mentor_translation import kazakh_on
from hospitality.staff_portal.mentor_words import KK, RU

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_MENTOR_NOTHING_TO_SPEAK: Final = "ERR-MENTOR-008"

VOICE_TABS: Final = frozenset({"quiz", "codex"})

# Знаков в одном куске озвучки: около 40 секунд чтения. Предел порта — 3000 знаков
# (`MAX_SYNTHESIS_CHARS`), но статью одним куском телефон ждал бы десятки секунд.
PART_MAX_CHARS: Final = 600

# Разметка ответа модели, которую экран рисует (`mentor_chat.js`), а голос читать не должен.
_CITATION = re.compile(r"\[Статья (\d+(?:-\d+)?)\]")
_LINE_MARK = re.compile(r"^(?:#{1,4}|[-*•])\s+", re.MULTILINE)
_GRADE = re.compile(r"^\s*Оценка:?\s*(частично верно|неверно|верно)\.?\s*", re.IGNORECASE)
# По-казахски строка оценки обязана кончиться, как у `grades.py`: «дұрыс, бірақ…» — не оценка.
_GRADE_KK = re.compile(
    r"^\s*Баға:?\s*(жартылай дұрыс|дұрыс емес|дұрыс|қате)[ \t]*(?:[.!]\s*|\n\s*|\Z)", re.IGNORECASE
)
# Конец строки или предложения; «1. » — номер пункта, а не конец.
_BOUNDARY = re.compile(r"\n|(?<=[^\d\s][.!?…])\s")


class VoiceTarget(enum.StrEnum):
    """Что прослушать — ссылка на показанное сервером, а не сам текст."""

    QUESTION = "question"
    VERDICT = "verdict"
    ARTICLE = "article"


@dataclass(frozen=True)
class Speech:
    """Что прочитать вслух: язык голоса и куски текста."""

    language: SpeechLanguage
    parts: list[str]


def switched_on(config: TenantConfig | None) -> bool:
    """Голос у отеля: включены раздел «Наставник» и сам голос."""
    return config is not None and config.mentor_enabled and config.mentor_voice_enabled


def open_for(staff: StaffContext, config: TenantConfig | None) -> bool:
    """Кнопки голоса этому сотруднику: голос у отеля и отметка `voice` («Наставника»
    проверил `mentor.require_section`)."""
    return switched_on(config) and ai_consent.has(staff, AiSection.MENTOR_VOICE)


async def page_context(
    staff: StaffContext, config: TenantConfig, tab: str, chosen: mentor_api.LearnerLanguage
) -> dict[str, Any]:
    """Состояние для `static/mentor_voice.js` на «Тренировке» и «Кодексе»; голоса нет — пусто.

    `shown` — что сейчас открыто в «Тренировке»: вопрос или последний разбор, его язык и можно
    ли о нём говорить вслух. Отвечает ли сервис речи и на каких языках у него есть голос,
    страница узнаёт сама (`GET …/voice`): проверка при лежащем сервисе ждала бы секунды и
    держала бы всю страницу. Слова экрана — на языке занятия `chosen`.
    """
    if tab not in VOICE_TABS or not open_for(staff, config):
        return {}
    words = mentor_words.VOICE[chosen]
    state: dict[str, Any] = {
        "api": f"/staff/{staff.tenant_slug}/api/mentor/voice",
        "texts": words,
        "max_seconds": MAX_AUDIO_SECONDS,
        "shown": await _shown(staff.user_id, config) if tab == "quiz" else None,
    }
    return {
        "voice": state,
        "voice_notice": words["codex_notice" if tab == "codex" else "notice"],
        "check_button": words["check_button"],
    }


async def _shown(user_id: uuid.UUID, config: TenantConfig) -> dict[str, Any] | None:
    conversation = await mentor_api.get_conversation(user_id, mentor_api.ConversationMode.QUIZ)
    if conversation is None:
        return None
    if conversation.quiz_question is not None:
        question = await mentor_language.open_question(user_id, config)
        if question is None:
            return None
        target, number, language = (
            VoiceTarget.QUESTION,
            question.article_number,
            question.language,
        )
    else:
        # Проверка могла оборваться: разбор — только последняя реплика, а не прошлый.
        last = conversation.messages[-1] if conversation.messages else None
        if last is None or not last.cited_articles:
            return None
        target, number, language = (
            VoiceTarget.VERDICT,
            last.cited_articles[0],
            verdict_language(last.text),
        )
    article = (await mentor_api.get_articles([number])).get(number)
    approved = (
        article is not None
        and await _approved(article)
        and await _taught_in(article, language, config)
    )
    return {"target": target.value, "approved": approved, "language": language.value}


def _verdict(conversation: mentor_api.ConversationRead) -> tuple[str | None, str]:
    """`(номер статьи, текст)` последнего разбора; разбор — ответ наставника со статьёй."""
    for message in reversed(conversation.messages):
        if message.role is mentor_api.MessageRole.ASSISTANT and message.cited_articles:
            return message.cited_articles[0], message.text
    return None, ""


async def _approved(article: mentor_api.CodexArticleRead) -> bool:
    return (await mentor_api.codex_approval()).approves(article.chapter_number)


async def _taught_in(
    article: mentor_api.CodexArticleRead,
    language: mentor_api.LearnerLanguage,
    config: TenantConfig,
) -> bool:
    """Учит ли статья на этом языке сейчас: казахский — пока перевод проверен и флаг включён."""
    if language is RU:
        return True
    return kazakh_on(config) and await taught_language(article, language) is language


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


async def require_voiced_question(user_id: uuid.UUID, config: TenantConfig) -> None:
    """Голосом отвечают только на открытый вопрос (ERR-MENTOR-003) утверждённой главы."""
    await _spoken_article((await _open_question(user_id, config)).article_number)


async def _open_question(user_id: uuid.UUID, config: TenantConfig) -> mentor_api.QuizQuestion:
    """Тот же вопрос, на который примет ответ «Проверить»: снят — ERR-MENTOR-003."""
    question = await mentor_api.active_quiz_question(user_id)
    require_kazakh_on(question.language, kazakh_on=kazakh_on(config))
    return question


async def answer_language(user_id: uuid.UUID, config: TenantConfig) -> SpeechLanguage:
    """Отвечают на языке занятия, даже когда статья без перевода и вопрос остался русским."""
    return SpeechLanguage((await mentor_language.lesson_language(user_id, config)).chosen.value)


async def spoken(
    user_id: uuid.UUID, config: TenantConfig, target: VoiceTarget, article_number: str | None
) -> Speech:
    """Озвучка: вопрос — со статьёй, разбор — с источником, статья — дословно (§4, §5)."""
    if target is VoiceTarget.ARTICLE:
        article = await _spoken_article(article_number)
        chosen = (await mentor_language.lesson_language(user_id, config)).chosen
        language = await taught_language(article, chosen)
        return _speech(target, article, language, article.text_in(language).body)
    if target is VoiceTarget.QUESTION:
        question = await _open_question(user_id, config)
        article = await _spoken_article(question.article_number)
        return _speech(target, article, question.language, plain(question.text, question.language))
    conversation = await mentor_api.get_conversation(user_id, mentor_api.ConversationMode.QUIZ)
    cited, verdict = _verdict(conversation) if conversation else (None, "")
    article = await _spoken_article(cited)
    language = verdict_language(verdict)
    if not await _taught_in(article, language, config):
        raise nothing_to_speak()
    return _speech(target, article, language, _grade_aloud(plain(verdict, language)))


def _speech(
    target: VoiceTarget,
    article: mentor_api.CodexArticleRead,
    language: mentor_api.LearnerLanguage,
    text: str,
) -> Speech:
    """Текст вместе со словами голоса о статье — всё на одном языке: его читает один голос."""
    shown = article.text_in(language)
    whole = mentor_words.SPOKEN[language][target.value].format(
        number=article.number, title=shown.title, source=shown.source.rstrip("."), text=text
    )
    return Speech(language=SpeechLanguage(language.value), parts=split_parts(whole))


def plain(text: str, language: mentor_api.LearnerLanguage = RU) -> str:
    """Текст модели без разметки: «[Статья 30]» — «статья 30», без звёздочек и маркеров."""
    named = _CITATION.sub(
        lambda match: mentor_api.article_label(match.group(1), language).lower(),
        text.replace("**", ""),
    )
    return _LINE_MARK.sub("", named).strip()


def _grade_aloud(verdict: str) -> str:
    """«Оценка: частично верно» — «Частично верно.», как цветная метка на экране."""
    grade = _GRADE_KK if verdict_language(verdict) is KK else _GRADE
    return grade.sub(lambda match: f"{match.group(1).capitalize()}. ", verdict, count=1)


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
