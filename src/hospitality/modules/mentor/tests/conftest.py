"""Фикстуры тестов модуля mentor (spec 0048) — канон `modules/requests/tests/conftest.py`:
общие DB-фикстуры реимпортируются из `tests/conftest.py`.

F811 отключён на файл: фикстура-параметр (`canonical_database` в `two_tenants`)
обязана называться как реимпортированная фикстура — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from datetime import date

import pytest
from sqlalchemy import select

from hospitality.modules.mentor.api import (
    ARTICLE_EMBEDDING_DIMENSIONS,
    CodexFile,
    LessonRead,
    MessageRole,
    NewMentorMessage,
    QuizGrade,
    get_articles,
    mark_translation_checked,
    open_lesson,
    record_lesson_answer,
    replace_codex,
    start_lesson_question,
)
from hospitality.modules.mentor.lesson_models import MentorLessonAssignment
from hospitality.modules.mentor.models import MentorCodexArticle
from hospitality.platform.models import Tenant, User
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    _clean_log_context,
    _isolated_event_subscribers,
    canonical_database,
    fake_file_storage,
    migrated_database_name,
)

HEAD = "Название: Кодекс отеля «Тест»\nСтатус: Проект\n"

# Образец разметки — из тестов «Наставника» (`tests/test_kodeks.py`), статьи 2-1 и 3
# удлинены до тренировочных (от 250 знаков).
LONG = "Гость должен получить ответ в течение десяти минут, а если ответа нет — извинение. " * 4
BODY = f"""# Общая часть
## Раздел 1. Общие положения
### Глава 1. О кодексе
> Основание: проба.
#### Статья 1. Первая
1. Пункт:
1) подпункт;
2) ещё подпункт.
2. Второй пункт.
Источник: проба.
# Особенная часть
## Раздел 2. Служба
### Глава 2. Консьерж
#### Статья 2. Вторая
Абзац без номера.
Источник: проба.
#### Статья 2-1. Вставка
1. {LONG}
Источник: проба.
### Глава 3. Портье
#### Статья 3. Третья
1. {LONG}
Источник: стандарт портье.
"""


def codex_files(body: str = BODY, head: str = HEAD) -> list[CodexFile]:
    return [CodexFile(name="10_body.md", text=body), CodexFile(name="00_head.md", text=head)]


def unit_vector(index: int) -> list[float]:
    """Единичный вектор по оси `index`: ближайший к нему — он сам."""
    vector = [0.0] * ARTICLE_EMBEDDING_DIMENSIONS
    vector[index] = 1.0
    return vector


@pytest.fixture
async def two_tenants(canonical_database: None) -> tuple[uuid.UUID, uuid.UUID]:
    """Два тенанта в реестре — «Hotel A» и «Hotel B» (канон test_tenant_isolation)."""
    async with platform_session_scope() as session:
        tenant_a = Tenant(slug="hotel-a", name="Hotel A")
        tenant_b = Tenant(slug="hotel-b", name="Hotel B")
        session.add_all([tenant_a, tenant_b])
        await session.flush()
        return (tenant_a.id, tenant_b.id)


async def make_user(display_name: str) -> uuid.UUID:
    """Платформенный User: `user_id` — FK на `users`, случайный uuid БД не пропустит."""
    async with platform_session_scope() as session:
        user = User(display_name=display_name)
        session.add(user)
        await session.flush()
        return user.id


# Кодекс «Урока дня» (spec 0114): глава → статьи (название, текст). Номера глав и статей
# сквозные и даются по порядку, поэтому вставка впереди сдвигает нумерацию, как в жизни.
type Chapters = dict[str, list[tuple[str, str]]]

LESSON_CHAPTERS: Chapters = {
    "О кодексе": [("Общие слова", f"Кодекс. {LONG}")],
    "Консьерж": [("Такси", f"Такси. {LONG}"), ("Музей", f"Музей. {LONG}")],
    "Портье": [("Встреча гостя", f"Встреча. {LONG}"), ("Жалоба гостя", f"Жалоба. {LONG}")],
}


async def lesson_codex(
    chapters: Chapters = LESSON_CHAPTERS,
    *,
    approved: Collection[str] | None = None,
    kazakh: str | None = None,
) -> None:
    """Загрузить кодекс; `approved` — главы со строкой «Утверждена:», `None` — вся редакция;
    `kazakh` — название статьи, у которой есть казахский текст (spec 0116 §3)."""
    lines = ["# Общая часть", "## Раздел 1. Служба"]
    article = 0
    for chapter, (title, articles) in enumerate(chapters.items(), 1):
        lines.append(f"### Глава {chapter}. {title}")
        if approved is not None and title in approved:
            lines.append("Утверждена: 01.12.2026, управляющий")
        for name, text in articles:
            article += 1
            lines += [f"#### Статья {article}. {name}", text, "Источник: проба."]
            if name == kazakh:
                lines += ["##### Қазақша. Бап", "Қазақша мәтін.", "Дереккөз: сынақ."]
    head = "Название: Кодекс\nСтатус: Утверждён\n" if approved is None else HEAD
    await replace_codex(
        codex_files("\n".join(lines) + "\n", head),
        embeddings=None,
        embedding_model=None,
        uploaded_by_user_id=None,
    )


async def assign_lesson(
    chapters: Sequence[str | tuple[int, str]], service_keys: Sequence[str] = ()
) -> None:
    """Назначить урок строкой таблицы: назначает менеджер с экрана — PR 2 spec 0114.
    Глава — название из `LESSON_CHAPTERS` (номер найдётся в кодексе) или снимок целиком."""
    async with session_scope() as session:
        rows = await session.execute(
            select(MentorCodexArticle.chapter_title, MentorCodexArticle.chapter_number)
        )
        numbers = {title: number for title, number in rows}
        refs = [(numbers[c], c) if isinstance(c, str) else c for c in chapters]
        session.add(
            MentorLessonAssignment(
                chapters=[{"number": number, "title": title} for number, title in refs],
                service_keys=list(service_keys),
            )
        )


def message(text: str, role: MessageRole = MessageRole.USER) -> NewMentorMessage:
    return NewMentorMessage(role=role, text=text, created_at=utc_now())


async def ask_lesson(
    user: uuid.UUID, number: str, day: date, *, services: Sequence[str] = ()
) -> None:
    """Открыть вопрос по статье урока — то, что делают «Начать» и «Дальше»."""
    lesson = await open_lesson(user, service_keys=services, today=day)
    entry = next(article for article in lesson.articles if article.number == number)
    question = message(f"Вопрос по статье {number}?", MessageRole.ASSISTANT)
    await start_lesson_question(user, lesson_on=day, entry=entry, question=question)


async def answer_lesson(
    user: uuid.UUID,
    number: str,
    grade: QuizGrade | None,
    day: date,
    *,
    services: Sequence[str] = (),
) -> LessonRead:
    """Вопрос по статье урока и ответ на него с оценкой `grade`."""
    await ask_lesson(user, number, day, services=services)
    article = (await get_articles([number]))[number]
    answered = await record_lesson_answer(
        user, lesson_on=day, article=article, answer=message("Ответ"), grade=grade
    )
    return answered.lesson


async def check_translations(marked_by: uuid.UUID, *numbers: str) -> dict[str, str]:
    """Отметить «Перевод проверен» у статей `numbers` (spec 0116 §4); ответ — отпечатки пар."""
    digests: dict[str, str] = {}
    for number, article in (await get_articles(numbers)).items():
        assert article.pair_digest is not None
        digests[number] = article.pair_digest
        await mark_translation_checked(
            number,
            digest=article.pair_digest,
            checked_on=date(2026, 12, 24),
            checker_title="портье",
            marked_by_user_id=marked_by,
        )
    return digests
