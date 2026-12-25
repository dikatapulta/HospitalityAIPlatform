"""«Итоги уроков» (spec 0114 §3, §9, #1617): назначить урок и сводка менеджеру — без имён."""

# ruff: noqa: F811

from __future__ import annotations

import html
import uuid

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.models import StaffRole
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import mentor_lesson_results
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_mentor import (  # noqa: F401  (фикстура-реимпорт)
    API,
    PAGE,
    Portal,
    _login,
    _mentor_models,
    _post,
    portal,
)
from hospitality.staff_portal.tests.test_mentor_assign import _as_manager, _categories
from hospitality.staff_portal.tests.test_mentor_lesson import (
    ASSIGN,
    RULE_CODEX,
    _assign,
    _consent,
    _lesson_hotel,
    _upload,
)
from hospitality.staff_portal.tests.test_mentor_results import _member


async def _results(portal: Portal) -> str:
    response = await portal.client.get(f"{PAGE}/lessons")
    assert response.status_code == 200, response.text
    return html.unescape(response.text)


async def _pass(tenant_id: uuid.UUID, user_id: uuid.UUID, grade: mentor_api.QuizGrade) -> None:
    """Сотрудник ресепшена прошёл сегодняшний урок, ответив на всё с оценкой `grade`."""
    today = utc_now().date()
    with tenant_context(tenant_id):
        lesson = await mentor_api.open_lesson(user_id, service_keys=["reception"], today=today)
        while (entry := lesson.current) is not None:
            article = await mentor_api.lesson_article(entry)
            assert article is not None
            roles = mentor_api.MessageRole
            question, answer = (
                mentor_api.NewMentorMessage(role=role, text="Текст", created_at=utc_now())
                for role in (roles.ASSISTANT, roles.USER)
            )
            await mentor_api.start_lesson_question(
                user_id, lesson_on=today, entry=entry, question=question
            )
            answered = await mentor_api.record_lesson_answer(
                user_id, lesson_on=today, article=article, answer=answer, grade=grade
            )
            lesson = answered.lesson


async def test_only_approved_chapters_can_be_assigned(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Неутверждённая глава — серым с подписью; мимо экрана — 409; «Снять» убирает раздел."""
    await _lesson_hotel(portal_hotel)
    await _categories(portal_hotel.tenant_id)
    await _as_manager(portal, portal_hotel)
    page = await _results(portal)
    assert "Урок дня пока никому не назначен" in page
    assert '<input type="checkbox" name="chapter" value="1">Глава 1. Администратор' in page
    grey = 'value="2" disabled>Глава 2. Консьерж — глава не утверждена'
    assert grey in page

    draft = await _post(portal.client, ASSIGN, {"chapters": [2], "service_keys": None})
    assert (draft.status_code, draft.json()["error"]["code"]) == (409, "ERR-MENTOR-006")
    unknown = await _post(portal.client, ASSIGN, {"chapters": [1], "service_keys": ["spa"]})
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (422, "ERR-AUTH-015")
    wrong: list[dict[str, object]] = [
        {"chapters": []},
        {"service_keys": None},
        {"chapters": [1], "service_keys": []},
    ]
    for body in wrong:
        assert (await _post(portal.client, ASSIGN, body)).status_code == 422, body

    created = await _post(portal.client, ASSIGN, {"chapters": [1], "service_keys": ["reception"]})
    page = await _results(portal)
    assert "<b>Глава 1. Администратор</b>" in page and "<span>Ресепшен</span>" in page
    archive = f"{ASSIGN}/{created.json()['id']}/archive"
    assert (await _post(portal.client, archive, {})).json() == {"archived": True}
    assert (await _post(portal.client, archive, {})).json() == {"archived": False}
    assert "Урок дня пока никому не назначен" in await _results(portal)


async def test_assignments_are_manager_only(portal: Portal, portal_hotel: PortalHotel) -> None:
    await _lesson_hotel(portal_hotel)
    assignment = await _assign(portal, portal_hotel)
    body = {"chapters": [1], "service_keys": None}
    for role in (StaffRole.STAFF, StaffRole.SENIOR):
        portal.client.cookies.clear()
        await _login(portal.client, portal_hotel, role)
        assert "Итоги уроков" not in (await portal.client.get(PAGE)).text
        assert (await portal.client.get(f"{PAGE}/lessons")).status_code == 403
        assert (await _post(portal.client, ASSIGN, body)).status_code == 403
        assert (await _post(portal.client, f"{ASSIGN}/{assignment}/archive", {})).status_code == 403
    await _as_manager(portal, portal_hotel)
    no_origin = await portal.client.post(f"{API}{ASSIGN}", json=body)
    assert no_origin.status_code == 403


async def test_summary_is_common_numbers_without_names(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    """Меньше трёх сотрудников — чисел нет; без отметки согласия — не в счёт; имён и `user_id`
    на странице нет никогда."""
    tenant_id = portal_hotel.tenant_id
    await _lesson_hotel(portal_hotel)
    await _categories(tenant_id)
    await _assign(portal, portal_hotel, "reception")
    names = ("Айгерим", "Бауыржан", "Вера", "Галина")
    staff = [await _member(tenant_id, name, "reception") for name in names]
    await _pass(tenant_id, staff[0], mentor_api.QuizGrade.WRONG)
    await _pass(tenant_id, staff[1], mentor_api.QuizGrade.PARTIAL)
    for user_id in staff[2:]:
        await _consent(user_id, tenant_id, given=False)
    page = await _results(portal)
    few = mentor_lesson_results.FEW_PEOPLE.format(count=3)
    assert few in page and "Урок прошли" not in page and "Выучено статей" not in page
    assert "Без отметки согласия на «Наставника» — 2 сотрудника" in page

    await _consent(staff[2], tenant_id, given=True)
    page = await _results(portal)
    assert "Урок прошли 2 из 3 сотрудников" in page and few not in page
    assert "Выучено статей — в среднем 0 из 2" in page
    assert "Чаще всего возвращаются" not in page  # ошиблись двое — статья выдала бы их
    await _pass(tenant_id, staff[2], mentor_api.QuizGrade.WRONG)
    page = await _results(portal)
    assert "Урок прошли 3 из 3 сотрудников" in page
    assert "Чаще всего возвращаются: статья 1 «Встреча гостя», статья 2 «Жалоба гостя»" in page
    for name, user_id in zip(names, staff, strict=True):
        assert name not in page and str(user_id) not in page


async def test_assignment_of_a_vanished_chapter_says_so(
    portal: Portal, portal_hotel: PortalHotel
) -> None:
    await _lesson_hotel(portal_hotel)
    await _assign(portal, portal_hotel)
    await _upload(
        portal_hotel.tenant_id, RULE_CODEX.replace("Глава 1. Администратор", "Глава 1. Стойка")
    )
    page = await _results(portal)
    assert mentor_lesson_results.NOT_TAUGHT in page and "Урок прошли" not in page
    # Ни одной утверждённой главы — вместо формы, в которой нечего отметить, объяснение.
    draft = RULE_CODEX.replace("Утверждена: 01.12.2026, управляющий\n", "").replace(
        "Тест»\n", "Тест»\nСтатус: проект\n", 1
    )
    await _upload(portal_hotel.tenant_id, draft)
    page = await _results(portal)
    assert mentor_lesson_results.NO_APPROVED in page and 'id="mentor-assign"' not in page
