"""Занятие по-казахски — данные (spec 0116 §5–6, §10 PR 2; issue #1619).

Выбор языка за сотрудником, вопрос помнит свой язык и снимается вместе с отметкой «Перевод
проверен», исправленный перевод возвращает статью урока только тем, кто учил её по-казахски, а
русское правило — всем; отметка «Неточность» помнит, под каким текстом нажали.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text

from hospitality.modules.mentor.api import (
    ERR_MENTOR_NO_QUIZ_QUESTION,
    LearnerLanguage,
    MessageRole,
    QuizGrade,
    QuizQuestion,
    active_quiz_question,
    article_flag_counts,
    delete_erased_staff_learning,
    get_articles,
    has_translated_articles,
    learner_language,
    lesson_article,
    my_article_flags,
    open_lesson,
    open_lesson_question,
    open_quiz_question,
    pick_translated_article,
    record_lesson_answer,
    record_quiz_answer,
    replace_codex,
    set_article_flag,
    set_learner_language,
    start_lesson_question,
    start_quiz_question,
    unmark_translation,
)
from hospitality.modules.mentor.lesson_models import LessonStep, MentorLessonItem
from hospitality.modules.mentor.tests.conftest import (
    LONG,
    assign_lesson,
    check_translations,
    codex_files,
    make_user,
    message,
)
from hospitality.modules.mentor.tests.test_lesson_upkeep import (  # noqa: F401  (фикстура)
    TODAY,
    hotels,
)
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

RU, KK = LearnerLanguage.RU, LearnerLanguage.KK
HEAD = "Название: Кодекс\n"
KK_LONG = "Қонаққа он минут ішінде жауап беріңіз, жауап болмаса — кешірім сұраңыз. " * 5
# Глава 1 утверждена: у статей 1 и 2 перевод есть, у статьи 3 нет. Глава 2 — проект.
CODEX = f"""# Служба приёма
## Раздел 1. Стойка
### Глава 1. Портье
Утверждена: 01.12.2026, управляющий
#### Статья 1. Встреча гостя
1. Встреча. {LONG}
Источник: стандарт приёма.
##### Қазақша. Қонақты қарсы алу
1. Қарсы алу. {KK_LONG}
Дереккөз: қабылдау стандарты.
#### Статья 2. Жалоба гостя
1. Жалоба. {LONG}
Источник: стандарт приёма.
##### Қазақша. Қонақтың шағымы
1. Шағым. {KK_LONG}
Дереккөз: қабылдау стандарты.
#### Статья 3. Багаж
1. Багаж. {LONG}
Источник: стандарт приёма.
### Глава 2. Консьерж
#### Статья 4. Такси
1. Такси. {LONG}
Источник: проба.
##### Қазақша. Такси шақыру
1. Такси. {KK_LONG}
Дереккөз: сынақ.
"""
KK_FIXED = CODEX.replace("1. Қарсы алу.", "1. Қонақты қарсы алу.")
RU_CHANGED = CODEX.replace("1. Встреча.", "1. Встреча гостя.")


async def _load(body: str = CODEX) -> None:
    await replace_codex(
        codex_files(body, HEAD), embeddings=None, embedding_model=None, uploaded_by_user_id=None
    )


async def _ask_quiz(user: uuid.UUID, number: str, language: LearnerLanguage) -> None:
    await start_quiz_question(
        user,
        article_number=number,
        question=message("Не істейсіз?", MessageRole.ASSISTANT),
        language=language,
    )


async def _learn(user: uuid.UUID, number: str, language: LearnerLanguage) -> None:
    """Урок: вопрос по статье `number` на `language` и верный ответ."""
    lesson = await open_lesson(user, service_keys=[], today=TODAY)
    entry = next(article for article in lesson.articles if article.number == number)
    question = message("Сұрақ?", MessageRole.ASSISTANT)
    await start_lesson_question(
        user, lesson_on=TODAY, entry=entry, question=question, language=language
    )
    article = await lesson_article(entry)
    assert article is not None
    await record_lesson_answer(
        user,
        lesson_on=TODAY,
        article=article,
        answer=message("Ответ"),
        grade=QuizGrade.CORRECT,
        language=language,
    )


async def _items(user: uuid.UUID) -> dict[str, tuple[LessonStep, LearnerLanguage]]:
    async with session_scope() as session:
        rows = await session.scalars(
            select(MentorLessonItem).where(MentorLessonItem.user_id == user)
        )
        return {row.article_number: (row.step, row.language) for row in rows}


async def test_language_is_the_employees_own_choice(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Умолчание — русский; повтор и смена — та же строка; чужой отель выбора не видит."""
    tenant_a, tenant_b = two_tenants
    mine, other = await make_user("Айгерим"), await make_user("Тимур")
    with tenant_context(tenant_a):
        assert await learner_language(mine) is RU
        for language in (KK, KK, RU, KK):
            await set_learner_language(mine, language)
            assert await learner_language(mine) is language
        assert await learner_language(other) is RU
        async with session_scope() as session:
            assert await session.scalar(text("SELECT count(*) FROM mentor_learner_settings")) == 1
    with tenant_context(tenant_b):
        assert await learner_language(mine) is RU
        async with session_scope() as session:
            assert await session.scalar(text("SELECT count(*) FROM mentor_learner_settings")) == 0
        assert await delete_erased_staff_learning([mine]) == 0
    with tenant_context(tenant_a):
        await set_learner_language(other, KK)
        assert await delete_erased_staff_learning([mine]) == 1
        assert (await learner_language(mine), await learner_language(other)) == (RU, KK)


async def test_only_checked_translations_of_approved_chapters_are_picked(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    user = await make_user("Айгерим")
    with tenant_context(two_tenants[0]):
        assert not await has_translated_articles()  # кодекса ещё нет
        await _load()
        assert not await has_translated_articles()
        assert await pick_translated_article(exclude=[]) is None  # переводы есть, отметок нет
        digest = (await check_translations(user, "1"))["1"]
        assert await has_translated_articles()
        for _ in range(5):
            picked = await pick_translated_article(exclude=["2", "3"])
            assert picked is not None and picked.number == "1"
        assert await pick_translated_article(exclude=["1"]) is None  # недавно спрошена
        # Глава снова проект, утверждена другая: отметка цела, а перевод уже не проверенный.
        approval = "Утверждена: 01.12.2026, управляющий\n"
        chapter = "### Глава 2. Консьерж\n"
        await _load(CODEX.replace(approval, "").replace(chapter, chapter + approval))
        assert not await has_translated_articles()
        await _load()
        assert await has_translated_articles()
        await unmark_translation(digest)
        assert not await has_translated_articles()
    with tenant_context(two_tenants[1]):
        assert not await has_translated_articles()


async def test_quiz_question_remembers_its_language_and_dies_with_the_mark(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Перевод вопроса потерял отметку — вопроса нет, как без статьи; русский это не трогает."""
    user = await make_user("Айгерим")
    with tenant_context(two_tenants[0]):
        await _load()
        digest = (await check_translations(user, "1"))["1"]
        await _ask_quiz(user, "1", KK)
        asked = QuizQuestion(article_number="1", text="Не істейсіз?", language=KK)
        assert await active_quiz_question(user) == asked
        article = (await get_articles(["1"]))["1"]

        await unmark_translation(digest)
        assert await open_quiz_question(user) is None
        with pytest.raises(AppError) as closed:
            await active_quiz_question(user)
        assert closed.value.code == ERR_MENTOR_NO_QUIZ_QUESTION
        # Отметку сняли, пока модель писала разбор: оценка по непроверенному тексту не пишется.
        with pytest.raises(AppError) as late:
            await record_quiz_answer(
                user, article=article, answer=message("Амандасамын"), grade=None, language=KK
            )
        assert late.value.code == ERR_MENTOR_NO_QUIZ_QUESTION

        await check_translations(user, "1")
        assert await open_quiz_question(user) == asked
        await _load(KK_FIXED)  # перевод исправлен — и ждёт новой проверки
        assert await open_quiz_question(user) is None

        await _ask_quiz(user, "1", RU)
        opened = await open_quiz_question(user)
        assert opened is not None and opened.language is RU


async def test_lesson_question_dies_with_the_mark(
    hotels: tuple[uuid.UUID, uuid.UUID],  # noqa: F811  (фикстура)
) -> None:
    user = await make_user("Айгерим")
    with tenant_context(hotels[0]):
        await _load()
        digest = (await check_translations(user, "1"))["1"]
        await assign_lesson(["Портье"])
        lesson = await open_lesson(user, service_keys=[], today=TODAY)
        question = message("Сұрақ?", MessageRole.ASSISTANT)
        await start_lesson_question(
            user, lesson_on=TODAY, entry=lesson.articles[0], question=question, language=KK
        )
        asked = await open_lesson_question(user)
        assert (asked.article.number, asked.language) == ("1", KK)
        await unmark_translation(digest)
        with pytest.raises(AppError) as closed:
            await open_lesson_question(user)
        assert closed.value.code == ERR_MENTOR_NO_QUIZ_QUESTION
        with pytest.raises(AppError):
            await record_lesson_answer(
                user,
                lesson_on=TODAY,
                article=asked.article,
                answer=message("Ответ"),
                grade=QuizGrade.CORRECT,
                language=KK,
            )


async def test_fixed_translation_returns_only_to_those_who_learned_in_kazakh(
    hotels: tuple[uuid.UUID, uuid.UUID],  # noqa: F811  (фикстура)
) -> None:
    """§6: правка перевода — новая статья учившим по-казахски; русского правила — всем."""
    kazakh, russian = await make_user("Айгерим"), await make_user("Анна")
    with tenant_context(hotels[0]):
        await _load()
        await check_translations(kazakh, "1", "2")
        await assign_lesson(["Портье"])
        await _learn(kazakh, "1", KK)
        await _learn(kazakh, "2", RU)  # язык сменили посреди урока — расписание одно
        await _learn(russian, "1", RU)
        learned = LessonStep.LEARNING
        assert (await _items(kazakh))["1"] == (learned, KK)
        assert (await _items(kazakh))["2"] == (learned, RU)

        await _load()  # та же редакция ничего не меняет
        assert (await _items(kazakh))["1"] == (learned, KK)
        await _load(KK_FIXED)
        assert (await _items(kazakh))["1"] == (LessonStep.NEW, RU)
        assert (await _items(kazakh))["2"] == (learned, RU)
        assert (await _items(russian))["1"] == (learned, RU)

        await _load(RU_CHANGED)
        assert (await _items(kazakh))["1"][0] is LessonStep.NEW
        assert (await _items(russian))["1"][0] is LessonStep.NEW


async def test_renumbered_article_learned_in_kazakh_keeps_its_schedule(
    hotels: tuple[uuid.UUID, uuid.UUID],  # noqa: F811  (фикстура)
) -> None:
    """Вставка впереди сдвинула номера, пара текстов та же — учить заново нечего."""
    user = await make_user("Айгерим")
    inserted = CODEX.replace(
        "#### Статья 1. Встреча гостя",
        "#### Статья 1. Новая\n1. Новое правило.\nИсточник: проба.\n#### Статья 2. Встреча гостя",
    )
    for number, title in ((3, "Жалоба гостя"), (4, "Багаж"), (5, "Такси")):
        inserted = inserted.replace(f"Статья {number - 1}. {title}", f"Статья {number}. {title}")
    with tenant_context(hotels[0]):
        await _load()
        await check_translations(user, "1")
        await assign_lesson(["Портье"])
        await _learn(user, "1", KK)
        await _load(inserted)
        assert (await _items(user))["2"] == (LessonStep.LEARNING, KK)


async def test_flag_remembers_the_text_it_was_pressed_under(
    two_tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Правка перевода снимает отметки только под казахским текстом, русского правила — все."""
    kazakh, russian = await make_user("Айгерим"), await make_user("Анна")
    both = [kazakh, russian]
    with tenant_context(two_tenants[0]):
        await _load()
        assert await set_article_flag(kazakh, "1", flagged=True, language=KK)
        assert await set_article_flag(russian, "1", flagged=True)
        assert await set_article_flag(kazakh, "3", flagged=True, language=KK)  # перевода нет
        first, third = await article_flag_counts(user_ids=both)
        assert (first.article_number, first.count, first.kazakh_count) == ("1", 2, 1)
        assert (third.article_number, third.count, third.kazakh_count) == ("3", 1, 0)
        await _load(KK_FIXED)
        assert await my_article_flags(kazakh) == {"3"}
        assert await my_article_flags(russian) == {"1"}
        await _load(KK_FIXED.replace("1. Встреча.", "1. Встреча гостя."))
        assert await my_article_flags(russian) == set()


def test_quiz_question_defaults_to_russian() -> None:
    """Вопрос, заданный до миграции 0159, языка не хранит — он русский."""
    assert QuizQuestion(article_number="1", text="?").language is RU
