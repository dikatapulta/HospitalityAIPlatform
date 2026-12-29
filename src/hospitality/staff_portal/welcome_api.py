"""Действия Welcome-тренинга (spec 0118 §11; #1886): дорожка, место, шаг, проверка, дела, язык.

Канон `mentor_flag_api.py`: CSRF-щит `browser.require_json_same_origin`, любой уровень
(docs/RBAC.md), раздел выключен у отеля — 404. Всё — только своё: `user_id` вошедшего.
Повторяемо (P-8): на слабом интернете страница шлёт то же ещё раз. Модели нет — проверяет
программа. Скрипты — `static/welcome.js` и `static/welcome_test.js`.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.logging import get_logger
from hospitality.staff_portal import pages, welcome
from hospitality.staff_portal.browser import require_json_same_origin

logger = get_logger(module=__name__)

router = APIRouter(prefix="/{tenant_slug}/api/welcome", tags=["staff-portal"])

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TracksBody(_Body):
    """Кем и где работает; пусто — ни на одной дорожке."""

    tracks: list[Annotated[str, StringConstraints(max_length=150)]] = Field(max_length=20)


class CardBody(_Body):
    card: int = Field(ge=0, le=100)
    digest: Digest


class FinishBody(_Body):
    digest: Digest


class AnswerBody(_Body):
    attempt_id: uuid.UUID
    turn: int = Field(ge=0, le=1000)
    choice: int = Field(ge=0, le=20)


class TaskBody(_Body):
    done: bool


class LanguageBody(_Body):
    language: mentor_api.LearnerLanguage


class Onward(BaseModel):
    """Куда идти после записи: адрес считает сервер — у новой редакции шаги другие."""

    href: str


async def _actor(request: Request) -> tuple[StaffContext, TenantConfig]:
    require_json_same_origin(request)
    staff = await pages.any_role(request)
    return staff, await welcome.require_section(staff)


@router.post("/tracks")
async def choose_tracks(request: Request, body: TracksBody) -> Onward:
    """Ответ «кем и где вы работаете»; дорожки с таким названием нет — 409 ERR-MENTOR-013."""
    staff, _ = await _actor(request)
    await mentor_api.choose_welcome_tracks(welcome.learner_of(staff), body.tracks)
    return Onward(href=await welcome.now_path(staff))


@router.post("/steps/{step_key}/card")
async def save_card(request: Request, step_key: str, body: CardBody) -> dict[str, bool]:
    """Карточка, до которой дочитал: сюда вернётся вошедший снова."""
    staff, _ = await _actor(request)
    await mentor_api.save_welcome_card(
        welcome.learner_of(staff), step_key, card=body.card, digest=body.digest
    )
    return {"saved": True}


@router.post("/steps/{step_key}/finish")
async def finish_step(request: Request, step_key: str, body: FinishBody) -> Onward:
    """Шаг пройден; в ответе — следующий."""
    staff, _ = await _actor(request)
    course = await mentor_api.finish_welcome_step(
        welcome.learner_of(staff), step_key, digest=body.digest
    )
    return Onward(href=welcome.after_step(staff, course, step_key)["href"])


@router.post("/test")
async def start_test(request: Request) -> mentor_api.WelcomeTestRead:
    """Начать проверку или вернуться к начатой; не все шаги пройдены — 409 ERR-MENTOR-013."""
    staff, config = await _actor(request)
    return await mentor_api.start_welcome_test(
        welcome.learner_of(staff), pass_percent=config.mentor_welcome_pass_percent
    )


@router.post("/test/answer")
async def answer_test(request: Request, body: AnswerBody) -> mentor_api.WelcomeAnswer:
    """Разбор ответа сразу; повтор того же ответа отдаёт тот же разбор."""
    staff, _ = await _actor(request)
    return await mentor_api.answer_welcome_question(
        welcome.learner_of(staff), body.attempt_id, turn=body.turn, choice=body.choice
    )


@router.post("/tasks/{task_key}")
async def mark_task(request: Request, task_key: str, body: TaskBody) -> TaskBody:
    """Дело первой недели: отметить или снять свою отметку, пока её не подтвердили."""
    staff, _ = await _actor(request)
    await mentor_api.mark_welcome_task(welcome.learner_of(staff), task_key, done=body.done)
    return body


@router.post("/language")
async def choose_language(request: Request, body: LanguageBody) -> LanguageBody:
    """Язык тренинга — тот же выбор, что у занятий «Наставника» (spec 0116 §5)."""
    staff, _ = await _actor(request)
    await mentor_api.set_learner_language(staff.user_id, body.language)
    # Без `user_id` и без выбора: по `correlation_id` лог назвал бы язык сотрудника (PII_REGISTRY).
    logger.info("mentor_language_chosen")
    return body
