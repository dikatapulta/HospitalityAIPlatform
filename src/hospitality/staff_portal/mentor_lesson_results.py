"""«Итоги уроков» «Наставника» (spec 0114 §3, §9, #1617): назначить «Урок дня» службам и сводка
за неделю — общая картина без имён и рейтингов.

Тот же вид, что «Итоги экзаменов» (`mentor_results.py`): сверху форма, ниже — раздел на каждое
действующее назначение. Отличия: главы — только утверждённые, остальные видны серым, а в разделе
— числа, а не карточки служб с именами. Считаются те же люди: действующие сотрудники с отметкой
согласия; меньше трёх — чисел нет (`mentor_api.lesson_summaries`). Права — `mentor.page_role`
(менеджер); действия — `mentor_lesson_api.py`.
"""

from __future__ import annotations

from typing import Any, Final

from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.humanize import plural
from hospitality.staff_portal import mentor_lesson, mentor_results
from hospitality.staff_portal.mentor_assignments import topic_label
from hospitality.staff_portal.team import service_choices

# Тексты — spec 0114 §9, запись founder-review PR экрана (#1617).
TAB_TITLE: Final = "Итоги уроков"
ASSIGN_HINT: Final = (
    "До трёх вопросов в день на сотрудника: сначала правило, потом вопрос. Ошибка возвращается "
    "через пару дней. Урок учит только по утверждённым главам."
)
NOT_APPROVED: Final = "глава не утверждена"
NO_APPROVED: Final = (
    "Урок учит только по утверждённым главам, а их в кодексе пока нет. Утвердите главу — "
    "и её можно будет назначить."
)
ASSIGN_TEXTS: Final = {
    "chapters_error": mentor_results.ASSIGN_TEXTS["chapters_error"],
    "services_error": mentor_results.ASSIGN_TEXTS["services_error"],
    "archive_confirm": (
        "Снять урок? Эти главы перестанут приходить сотрудникам, а сводка по ним пропадёт с "
        "этой страницы."
    ),
    "failed": mentor_results.ASSIGN_TEXTS["failed"],
}
PERIOD: Final = "За 7 дней"
PASSED: Final = "Урок {verb} {passed} из {members} {people}"
LEARNED: Final = "Выучено статей — в среднем {learned} из {articles}"
RETURNING: Final = "Чаще всего возвращаются: {articles}"
FEW_PEOPLE: Final = "Мало сотрудников для сводки — она видна от {count} человек."
NOT_TAUGHT: Final = (
    "Этих глав нет среди утверждённых в нынешнем кодексе — урока по ним сейчас нет. Снимите "
    "назначение или утвердите главу."
)
CONSENT_NOTE: Final = (
    "Без отметки согласия на «Наставника» — {count} {people}: урок им не виден, в сводке их нет."
)


async def results_context(
    staff: StaffContext, config: TenantConfig, *, outline: list[dict[str, Any]]
) -> dict[str, Any]:
    """Форма назначения (`outline` — оглавление кодекса по частям) и разделы со сводкой."""
    members, without_consent = await mentor_results.taught_members(staff.tenant_id)
    assignments = await mentor_api.list_lesson_assignments()
    summaries = await mentor_api.lesson_summaries(
        assignments,
        learners={member.user_id: member.service_keys for member in members},
        today=mentor_lesson.hotel_today(config),
    )
    choices = service_choices(await requests_api.list_categories())
    names = {choice["key"]: choice["name"] for choice in choices}
    groups = await _approved_outline(outline)
    return {
        "tab_title": TAB_TITLE,
        "assign_api": f"/staff/{staff.tenant_slug}/api/mentor/lesson/assignments",
        "assign_outline": groups,
        "can_assign": any(chapter["approved"] for g in groups for chapter in g["chapters"]),
        "no_approved_text": NO_APPROVED,
        "not_approved": NOT_APPROVED,
        "assign_services": choices,
        "assign_hint": ASSIGN_HINT,
        "assign_texts": ASSIGN_TEXTS,
        "consent_note": _consent_note(without_consent),
        "period": PERIOD,
        "sections": [
            _section(assignment, summaries[assignment.id], names, config)
            for assignment in assignments
        ],
    }


async def _approved_outline(outline: list[dict[str, Any]]) -> list[dict[str, Any]]:
    approval = await mentor_api.codex_approval()
    return [
        {
            "title": group["title"],
            "chapters": [
                {**chapter, "approved": approval.approves(chapter["number"])}
                for chapter in group["chapters"]
            ],
        }
        for group in outline
    ]


def _section(
    assignment: mentor_api.LessonAssignmentRead,
    summary: mentor_api.LessonSummary,
    names: dict[str, str],
    config: TenantConfig,
) -> dict[str, Any]:
    title, chapters = topic_label(assignment)
    return {
        "id": str(assignment.id),
        "topic": title,
        "chapters": chapters,
        "meta": mentor_results.assignment_meta(assignment, names, config.tzinfo),
        "lines": summary_lines(summary) if summary.articles else [],
        "note": _note(summary),
    }


def _note(summary: mentor_api.LessonSummary) -> str | None:
    if not summary.articles:
        return NOT_TAUGHT
    if summary.numbers is None:
        return FEW_PEOPLE.format(count=mentor_api.LESSON_SUMMARY_MIN_PEOPLE)
    return None


def summary_lines(summary: mentor_api.LessonSummary) -> list[str]:
    """Строки сводки (§9): кто прошёл — числом, выучено — в среднем, что возвращается — статьями."""
    numbers = summary.numbers
    if numbers is None:
        return []
    lines = [
        PASSED.format(
            verb=plural(numbers.passed, "прошёл", "прошли", "прошли"),
            passed=numbers.passed,
            members=summary.members,
            people=plural(summary.members, "сотрудника", "сотрудников", "сотрудников"),
        ),
        LEARNED.format(learned=numbers.learned_average, articles=summary.articles),
    ]
    if numbers.returning:
        articles = ", ".join(f"статья {a.number} «{a.title}»" for a in numbers.returning)
        lines.append(RETURNING.format(articles=articles))
    return lines


def _consent_note(count: int) -> str | None:
    if not count:
        return None
    people = plural(count, "сотрудник", "сотрудника", "сотрудников")
    return CONSENT_NOTE.format(count=count, people=people)
