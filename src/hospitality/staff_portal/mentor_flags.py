"""«Проект кодекса» и «Неточность в статье» в кабинете (spec 0072 §6, варианты (в) и (б); #898).

Пометка проекта — шапка «Кодекса» и строка на «Экзамене», пока в шапке файла кодекса
«Статус: проект»; сдача на проекте пробная — «пробно» у итога в `mentor_results.py` и
`mentor_assignments.py`. Утверждение по главам (spec 0110 §3.2, #1612): есть строки
«Утверждена:» — у статьи неутверждённой главы на «Кодексе» и под ссылкой на неё в ответе
«Спросить», «Тренировки» и «Экзамена» пометка «Статья из проекта — ещё не утверждена»,
а «Экзамен» говорит, что пробная сдача — только с главой из проекта. Кнопка «Неточность в статье»
— у статьи «Кодекса» и под проверкой ответа «Тренировки», «Экзамена» и «Урока дня»: любой уровень,
только своя отметка (`mentor_flag_api.py`, `static/mentor_flags.js`). Число отметивших
по статье — раздел «Где ошибаются» (старший и менеджер); кто отметил, не видит никто.
"""

from __future__ import annotations

from typing import Any, Final

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.humanize import plural
from hospitality.staff_portal import mentor_words

# Тексты — показаны основателю 10.11 файлом диспетчеру; «Экзамен» — по варианту (в), текст
# диспетчера (docs/founder-review/2026-11-10-pr925-codex-draft-flags.md).
DRAFT_BADGE: Final = "Проект кодекса"
DRAFT_CODEX_TEXT: Final = (
    "Кодекс ещё утверждается. Заметили ошибку или устаревшее правило — нажмите "
    "«Неточность в статье» под статьёй."
)
DRAFT_EXAM_TEXT: Final = (
    "Экзамен идёт по проекту кодекса — это пробная сдача: в итоги она не пойдёт, пока кодекс "
    "не утвердят. Заметили неточность — отметьте её под проверкой ответа."
)
# Утверждение по главам — docs/founder-review/2026-12-23-pr1706-mentor-chapter-approval.md;
# пометка «проект» у статьи и кнопка «Неточность» — на двух языках, `mentor_words.py`.
APPROVED_LINE: Final = "Утверждена {date}, {position}"
CHAPTERS_BADGE: Final = "Не все главы утверждены"
CHAPTERS_EXAM_TEXT: Final = (
    "Экзамен по утверждённым главам идёт в итоги. Если в экзамене есть глава из проекта, "
    "это пробная сдача: в итоги она не пойдёт. Заметили неточность — отметьте её под "
    "проверкой ответа."
)
FLAGS_TITLE: Final = "Неточности в статьях"
FLAGS_HINT: Final = (
    "Статьи, у которых сотрудники нажали «Неточность в статье». Сверху — где отметок больше: "
    "их стоит проверить первыми. Новая редакция кодекса снимает отметки со статей, текст "
    "которых изменился."
)
FLAGS_EMPTY: Final = "Пока никто не отмечал неточностей."

# Вкладки, где видна кнопка: у статьи «Кодекса» и под проверкой ответа; пометка «проект» —
# ещё и под ответом «Спросить».
_FLAG_TABS: Final = frozenset({"codex", "quiz", "exam", "lesson"})
_MARK_TABS: Final = frozenset({*_FLAG_TABS, "ask"})


async def page_context(
    staff: StaffContext, tab: str, language: mentor_api.LearnerLanguage
) -> dict[str, Any]:
    """Пометка проекта («Кодекс», «Экзамен»), пометка «проект» у статей и кнопки отметки
    со своими отметками — на языке занятия `language`. `approval` — для пометки у статей
    «Кодекса» (`approval.marks`)."""
    if tab not in _MARK_TABS:
        return {}
    approval = await mentor_api.codex_approval()
    context: dict[str, Any] = {
        "approval": approval,
        "draft_mark": mentor_words.DRAFT_MARK[language],
        **_draft_banner(approval, tab),
    }
    if tab in _FLAG_TABS:
        context["flags"] = {
            "endpoint": f"/staff/{staff.tenant_slug}/api/mentor/flags",
            "mine": sorted(await mentor_api.my_article_flags(staff.user_id)),
            "texts": mentor_words.FLAG[language],
        }
    return context


def _draft_banner(approval: mentor_api.CodexApproval, tab: str) -> dict[str, Any]:
    """Строка проекта: «Кодекс» — по шапке, как до глав; «Экзамен» — пока не все главы
    утверждены (без строк «Утверждена:» — по шапке, spec 0072 §6)."""
    if tab == "codex":
        return {
            "codex_draft": approval.draft,
            "draft_badge": DRAFT_BADGE,
            "draft_text": DRAFT_CODEX_TEXT,
        }
    if tab != "exam":
        return {}
    if not approval.by_chapter:
        return {
            "codex_draft": approval.draft,
            "draft_badge": DRAFT_BADGE,
            "draft_text": DRAFT_EXAM_TEXT,
        }
    return {
        "codex_draft": not approval.approves_all(None),
        "draft_badge": CHAPTERS_BADGE,
        "draft_text": CHAPTERS_EXAM_TEXT,
    }


def approved_lines(codex: mentor_api.Codex) -> dict[int, str]:
    """Под заголовком утверждённой главы «Кодекса»: «Утверждена 01.12.2026, <должность>»."""
    return {
        chapter.number: APPROVED_LINE.format(
            date=f"{chapter.approved_on:%d.%m.%Y}", position=chapter.approved_by
        )
        for part in codex.parts
        for section in part.sections
        for chapter in section.chapters
        if chapter.approved_on is not None
    }


def flag_rows(counts: list[mentor_api.ArticleFlagCount]) -> list[dict[str, str]]:
    """Строки раздела «Неточности в статьях»: «Статья 14. …» — «3 сотрудника»; отмеченное под
    казахским текстом — отдельно: ошибка может быть только в переводе (spec 0116 §5)."""
    return [
        {"title": f"Статья {row.article_number}. {row.title}", "count": _flagged_by(row)}
        for row in counts
    ]


def _flagged_by(row: mentor_api.ArticleFlagCount) -> str:
    russian = row.count - row.kazakh_count
    parts = [_people(russian)] if russian else []
    if row.kazakh_count:
        parts.append(f"в казахском тексте — {_people(row.kazakh_count)}")
    return " · ".join(parts)


def _people(count: int) -> str:
    return f"{count} {plural(count, 'сотрудник', 'сотрудника', 'сотрудников')}"
