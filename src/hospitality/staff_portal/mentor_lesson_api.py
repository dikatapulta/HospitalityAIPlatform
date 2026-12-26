"""Действия «Урока дня» (spec 0114 §3, §6; #1617): ход урока сотрудника, «Назначить» и «Снять».

- `POST …/api/mentor/lesson/question` — вопрос по статье, на которой сотрудник остановился,
  потоком `mentor_api.stream_response`; перед текстом — событие `step`: номер вопроса, статья
  и правило, если его показывают до вопроса, на языке занятия (spec 0116 §5);
- `POST …/lesson/answer` — проверка ответа потоком; в `done` — пройден ли урок (`completed`) и
  разобрана ли оценка (`graded`);
- `POST …/lesson/assignments` и `…/{id}/archive` — менеджеру, как у экзамена
  (`mentor_assign_api.py`), но глава — хотя бы одна и только утверждённая.

Проверки по порядку: CSRF, личность, раздел и отметка согласия «Наставника», флаг урока
(выключен — 404). «Начать заново» урока — общий `…/mentor/reset` с режимом `lesson`.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from functools import partial

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from hospitality.ai.mentor import lesson as mentor_lesson_turn
from hospitality.ai.mentor.common import MentorEvent
from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.staff_portal import (
    mentor,
    mentor_language,
    mentor_lesson,
    mentor_translation,
    mentor_words,
)
from hospitality.staff_portal.browser import require_json_same_origin
from hospitality.staff_portal.mentor_api import (
    MentorStreamResponse,
    MessageBody,
    Providers,
    RoleDependency,
    stream_response,
)
from hospitality.staff_portal.mentor_assign_api import (
    MAX_ASSIGN_CHAPTERS,
    MAX_ASSIGN_SERVICES,
    AssignedView,
    ChapterNumber,
    ServiceKey,
)
from hospitality.staff_portal.mentor_limit import within_turn_limit
from hospitality.staff_portal.team import normalized_service_keys

router = APIRouter(prefix="/{tenant_slug}/api/mentor/lesson", tags=["staff-portal"])


class LessonAssignBody(BaseModel):
    """Главы — хотя бы одна; `service_keys=None` — всем, пустой список — 422."""

    model_config = ConfigDict(extra="forbid")

    chapters: list[ChapterNumber] = Field(min_length=1, max_length=MAX_ASSIGN_CHAPTERS)
    service_keys: list[ServiceKey] | None = Field(
        default=None, min_length=1, max_length=MAX_ASSIGN_SERVICES
    )


async def _actor(
    request: Request, role: RoleDependency = mentor.any_role
) -> tuple[StaffContext, TenantConfig]:
    require_json_same_origin(request)
    staff = await role(request)
    config = await mentor.require_section(staff)
    if not mentor_lesson.switched_on(config):
        raise HTTPException(status_code=404)
    return staff, config


def _turn(
    staff: StaffContext,
    events: AsyncGenerator[MentorEvent, None],
    flow: str,
    language: mentor_api.LearnerLanguage,
) -> MentorStreamResponse:
    return stream_response(
        within_turn_limit(staff, events),
        flow,
        error_text=partial(_error_text, language=language),
        unavailable=mentor_words.ERRORS[language]["unavailable"],
    )


def _error_text(error: AppError, language: mentor_api.LearnerLanguage) -> str:
    """«Нажмите „Новый вопрос“» «Тренировки» урок не говорит: такой кнопки в нём нет."""
    if error.code == mentor_api.ERR_MENTOR_NO_QUIZ_QUESTION:
        return mentor_words.ERRORS[language]["lesson_closed"]
    return mentor.error_text(error, language)


@router.post("/question", response_class=StreamingResponse)
async def lesson_question(request: Request, providers: Providers) -> MentorStreamResponse:
    """«Начать» и «Дальше»: следующий вопрос сегодняшнего урока; урок пройден — `error`."""
    staff, config = await _actor(request)
    language = (await mentor_language.lesson_language(staff.user_id, config)).chosen
    events = mentor_lesson_turn.next_lesson_question(
        staff.user_id,
        service_keys=staff.service_keys,
        today=mentor_lesson.hotel_today(config),
        providers=providers,
        language=language,
    )
    return _turn(staff, events, "lesson_question", language)


@router.post("/answer", response_class=StreamingResponse)
async def lesson_answer(
    request: Request, body: MessageBody, providers: Providers
) -> MentorStreamResponse:
    """«Проверить» ответ урока; вопроса нет или его статья сменилась — событие `error`."""
    staff, config = await _actor(request)
    events = mentor_lesson_turn.check_lesson_answer(
        staff.user_id,
        body.message,
        providers=providers,
        kazakh_on=mentor_translation.kazakh_on(config),
    )
    language = (await mentor_language.lesson_language(staff.user_id, config)).chosen
    return _turn(staff, events, "lesson_check", language)


@router.post("/assignments")
async def assign_lesson(request: Request, body: LessonAssignBody) -> AssignedView:
    """«Назначить» (менеджер): служба не из категорий отеля — 422 ERR-AUTH-015; ни одной
    утверждённой главы из отмеченных — 409 ERR-MENTOR-006; кодекса нет — 409 ERR-MENTOR-002."""
    staff, _ = await _actor(request, mentor.manager_role)
    service_keys = (
        []
        if body.service_keys is None
        else await normalized_service_keys(StaffRole.STAFF, body.service_keys)
    )
    assignment = await mentor_api.create_lesson_assignment(
        chapter_numbers=body.chapters,
        service_keys=service_keys,
        created_by_user_id=staff.user_id,
    )
    return AssignedView(id=assignment.id)


@router.post("/assignments/{assignment_id}/archive")
async def archive_lesson(request: Request, assignment_id: uuid.UUID) -> dict[str, bool]:
    """«Снять» (менеджер): повтор и чужое назначение — `archived: false`, ничего не меняется."""
    await _actor(request, mentor.manager_role)
    return {"archived": await mentor_api.archive_lesson_assignment(assignment_id)}
