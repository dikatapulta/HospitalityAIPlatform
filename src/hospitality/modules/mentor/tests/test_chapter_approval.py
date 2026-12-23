"""Утверждение по главам (spec 0110 §3.2, §11 первая строка; issue #1612).

Строка «Утверждена: <дата>, <должность>» разбирается; неутверждённая глава не попадает в
выбор статьи голоса и урока дня, экзамен по ней пробный; редакция без строк утверждения
ведёт себя по шапке, как до глав (spec 0072 §6). Кодекс — образец `conftest.py`: глава 1
(статья 1), глава 2 (2, 2-1), глава 3 (3); утверждаем главу 3.
"""

from __future__ import annotations

import re
import uuid
from datetime import date

import pytest

from hospitality.modules.mentor.api import (
    codex_approval,
    create_exam_assignment,
    get_articles,
    pick_quiz_article,
    replace_codex,
    start_assigned_exam,
    start_exam,
)
from hospitality.modules.mentor.codex import CodexApproval, CodexMarkupError, parse_codex
from hospitality.modules.mentor.tests.conftest import BODY, HEAD, codex_files, make_user
from hospitality.shared.tenancy import tenant_context

SIGNED = "Утверждена: 01.12.2026, руководитель отдела тренингов"
# Глава 3 «Портье» утверждена, главы 1 и 2 — проект; шапка — «Статус: Проект».
BY_CHAPTER = BODY.replace("### Глава 3. Портье\n", f"### Глава 3. Портье\n{SIGNED}\n")
APPROVED_HEAD = "Название: Кодекс отеля «Тест»\nСтатус: Утверждён\n"


def _parse(body: str) -> object:
    return parse_codex([("10.md", body), ("00.md", HEAD)])


async def _codex(body: str = BY_CHAPTER, head: str = HEAD) -> None:
    await replace_codex(
        codex_files(body, head), embeddings=None, embedding_model=None, uploaded_by_user_id=None
    )


def test_approval_line_is_parsed_under_chapter_heading() -> None:
    body = BY_CHAPTER.replace(
        "### Глава 1. О кодексе\n> Основание: проба.\n",
        ("### Глава 1. О кодексе\n> Основание: проба.\nутверждена: 5.1.2027,  управляющий\n"),
    )
    codex = parse_codex([("10.md", body), ("00.md", HEAD)])
    chapters = {c.number: c for p in codex.parts for s in p.sections for c in s.chapters}
    assert chapters[3].approved and chapters[3].approved_on == date(2026, 12, 1)
    assert chapters[3].approved_by == "руководитель отдела тренингов"
    assert chapters[1].approved_by == "управляющий" and chapters[1].note == "Основание: проба."
    assert not chapters[2].approved and chapters[2].approved_on is None
    assert codex.approval == CodexApproval(chapters={1: True, 2: False, 3: True}, draft=True)


def test_approval_line_inside_article_stays_its_paragraph() -> None:
    """Прежние кодексы перечитываются тем же разбором: строка в статье — её абзац."""
    body = BODY.replace("Абзац без номера.\n", f"Абзац без номера.\n{SIGNED}\n")
    codex = parse_codex([("10.md", body), ("00.md", HEAD)])
    assert SIGNED in codex.articles[1].body and not codex.approval.by_chapter


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("Утверждена: 01.12.2026", "строка утверждения: «Утверждена: 01.12.2026, должность»"),
        ("Утверждена: вчера, управляющий", "строка утверждения"),
        ("Утверждена: 31.02.2026, управляющий", "нет такой даты — 31.02.2026"),
        (f"{SIGNED}\n{SIGNED}", "у главы 3 вторая строка «Утверждена:»"),
    ],
)
def test_bad_approval_line_names_file_and_line(line: str, message: str) -> None:
    body = BODY.replace("### Глава 3. Портье\n", f"### Глава 3. Портье\n{line}\n")
    with pytest.raises(CodexMarkupError, match=re.escape(message)) as error:
        _parse(body)
    assert error.value.file_name == "10.md"
    heading = body.splitlines().index("### Глава 3. Портье") + 1
    assert error.value.line == heading + len(line.splitlines())


def test_approval_without_lines_follows_the_header() -> None:
    """Без строк «Утверждена:» — как до глав: утверждено или проект целиком, без пометок."""
    draft = CodexApproval(chapters={1: False, 2: False}, draft=True)
    assert not draft.approves(1) and not draft.approves_all(None) and not draft.marks(1)
    approved = CodexApproval(chapters={1: False, 2: False}, draft=False)
    assert approved.approves(2) and approved.approves_all([1, 2]) and not approved.marks(2)
    by_chapter = CodexApproval(chapters={1: True, 2: False}, draft=False)
    assert by_chapter.approves(1) and not by_chapter.approves(2) and by_chapter.marks(2)
    assert by_chapter.approves_all([1]) and not by_chapter.approves_all(None)


async def test_index_keeps_chapter_approval(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    tenant_a, tenant_b = two_tenants
    with tenant_context(tenant_a):
        await _codex()
        articles = await get_articles(["2", "3"])
        assert not articles["2"].chapter_approved and articles["3"].chapter_approved
        approval = await codex_approval()
        assert approval.by_chapter and approval.draft and approval.approves(3)
        assert approval.marks(2) and not approval.marks(3)
    with tenant_context(tenant_b):  # кодекса нет — утверждать нечего
        assert await codex_approval() == CodexApproval(chapters={}, draft=False)


async def test_voice_picks_only_approved_chapters(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    tenant_a, _ = two_tenants
    with tenant_context(tenant_a):
        await _codex()
        for _ in range(10):
            picked = await pick_quiz_article(
                chapter_number=None, near=None, exclude=[], approved_only=True
            )
            assert picked is not None and picked.number == "3"
        assert (
            await pick_quiz_article(chapter_number=2, near=None, exclude=[], approved_only=True)
            is None
        )
        # Текстовая «Тренировка» спрашивает и по проекту.
        text_quiz = await pick_quiz_article(chapter_number=2, near=None, exclude=[])
        assert text_quiz is not None and text_quiz.chapter_number == 2

        await _codex(BODY)  # редакция без строк, шапка «проект» — голосу учить нечему
        assert (
            await pick_quiz_article(chapter_number=None, near=None, exclude=[], approved_only=True)
            is None
        )
        await _codex(BODY, APPROVED_HEAD)  # утверждена целиком, как до глав
        assert await pick_quiz_article(chapter_number=2, near=None, exclude=[], approved_only=True)


async def test_exam_is_trial_by_its_chapters(two_tenants: tuple[uuid.UUID, uuid.UUID]) -> None:
    """Шапка «Статус: проект», глава 3 утверждена: экзамен по ней — зачётный."""
    tenant_a, _ = two_tenants
    user = await make_user("Айгерим")
    with tenant_context(tenant_a):
        await _codex()
        own = await start_exam(user, chapter_number=3, question_count=1, pass_percent=80)
        assert not own.on_draft_codex
        draft = await start_exam(user, chapter_number=2, question_count=1, pass_percent=80)
        whole = await start_exam(user, chapter_number=None, question_count=1, pass_percent=80)
        assert draft.on_draft_codex and whole.on_draft_codex

        async def assigned(chapters: list[int] | None) -> bool:
            assignment = await create_exam_assignment(
                chapter_numbers=chapters, service_keys=[], created_by_user_id=None
            )
            attempt = await start_assigned_exam(
                user, assignment.id, service_keys=[], question_count=1, pass_percent=80
            )
            return attempt.on_draft_codex

        assert not await assigned([3])
        assert await assigned([2, 3]) and await assigned(None)

        signed_all = BY_CHAPTER.replace(
            "### Глава 1. О кодексе\n", f"### Глава 1. О кодексе\n{SIGNED}\n"
        )
        signed_all = signed_all.replace(
            "### Глава 2. Консьерж\n", f"### Глава 2. Консьерж\n{SIGNED}\n"
        )
        await _codex(signed_all)  # все главы утверждены — шапка «проект» уже не решает
        assert not await assigned(None)
        await _codex(BY_CHAPTER, APPROVED_HEAD)  # шапка «утверждён», но глава 2 без строки
        assert await assigned([2])
