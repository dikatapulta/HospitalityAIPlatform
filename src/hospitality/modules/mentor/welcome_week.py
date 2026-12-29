"""Первая неделя новичка (spec 0118 §7): дело отмечает он сам, подтверждает другой человек.

Кто вправе подтверждать — менеджер или старший службы новичка — решает кабинет; здесь одно
правило, которое кабинет обойти не должен: себе не подтверждают.
"""

from __future__ import annotations

import uuid

from sqlalchemy import ColumnElement, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.welcome_models import MentorWelcomeTask
from hospitality.modules.mentor.welcome_schemas import WelcomeLearner
from hospitality.modules.mentor.welcome_store import load_learner, unavailable
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def mark_welcome_task(learner: WelcomeLearner, task_key: str, *, done: bool) -> None:
    """Отметка новичка; повтор ничего не меняет. Дела нет на его дорожке — ERR-MENTOR-013 (404),
    снимает уже подтверждённое — ERR-MENTOR-013 (409)."""
    async with session_scope() as session:
        await _require_task(session, learner, task_key)
        if done:
            await session.execute(
                insert(MentorWelcomeTask)
                .values(
                    id=uuid.uuid4(), user_id=learner.user_id, task_key=task_key, done_at=utc_now()
                )
                .on_conflict_do_nothing()
            )
            return
        await session.execute(
            delete(MentorWelcomeTask).where(
                *_own(learner.user_id, task_key), MentorWelcomeTask.confirmed_at.is_(None)
            )
        )
        if await _mark(session, learner.user_id, task_key) is not None:
            raise unavailable("task_confirmed")


async def confirm_welcome_task(
    learner: WelcomeLearner, task_key: str, *, confirmed: bool, actor_user_id: uuid.UUID
) -> None:
    """Подтвердить дело новичка `learner` или снять подтверждение. Не отмечено — ERR-MENTOR-013,
    так же — своё дело; повтор оставляет первое подтверждение."""
    if actor_user_id == learner.user_id:
        raise unavailable("own_task")
    async with session_scope() as session:
        await _require_task(session, learner, task_key)
        mark = await _mark(session, learner.user_id, task_key)
        if mark is None:
            raise unavailable("task_not_done")
        if confirmed and mark.confirmed_at is None:
            mark.confirmed_at, mark.confirmed_by_user_id = utc_now(), actor_user_id
        elif not confirmed:
            mark.confirmed_at = mark.confirmed_by_user_id = None
    logger.info(
        "mentor_welcome_task_confirmed",
        user_id=str(learner.user_id),
        task_key=task_key,
        confirmed=confirmed,
        actor_user_id=str(actor_user_id),
    )


async def _require_task(session: AsyncSession, learner: WelcomeLearner, task_key: str) -> None:
    mine = await load_learner(session, learner)
    if all(task.key != task_key for task in mine.tasks):
        raise unavailable("no_such_task", status_code=404)


async def _mark(
    session: AsyncSession, user_id: uuid.UUID, task_key: str
) -> MentorWelcomeTask | None:
    """Строка дела под блокировкой: снятие новичком и подтверждение идут по очереди."""
    mark: MentorWelcomeTask | None = await session.scalar(
        select(MentorWelcomeTask).where(*_own(user_id, task_key)).with_for_update()
    )
    return mark


def _own(user_id: uuid.UUID, task_key: str) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return MentorWelcomeTask.user_id == user_id, MentorWelcomeTask.task_key == task_key
