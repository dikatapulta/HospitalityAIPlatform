"""Курс и прогресс сотрудника в одной транзакции (spec 0118 §4–6) — общее для `welcome_*.py`.

Коды ошибок Welcome-тренинга — здесь же (docs/runbooks/errors.md, R-8).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Final, cast

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.learner import MentorLearnerSettings
from hospitality.modules.mentor.models import LearnerLanguage
from hospitality.modules.mentor.translations import _checks
from hospitality.modules.mentor.welcome_course import (
    Step,
    TrackChoice,
    WeekTask,
    WelcomeCourse,
    questions_of,
    resolve_tracks,
)
from hospitality.modules.mentor.welcome_models import (
    MentorWelcomeAttempt,
    MentorWelcomeCourse,
    MentorWelcomeLearner,
    MentorWelcomeStep,
)
from hospitality.modules.mentor.welcome_schemas import WelcomeCourseRead, WelcomeLearner
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

ERR_MENTOR_WELCOME_ARCHIVE: Final = "ERR-MENTOR-011"
ERR_MENTOR_WELCOME_MISSING: Final = "ERR-MENTOR-012"
ERR_MENTOR_WELCOME_UNAVAILABLE: Final = "ERR-MENTOR-013"
ERR_MENTOR_WELCOME_CHANGED: Final = "ERR-MENTOR-014"


def unavailable(reason: str, *, status_code: int = 409) -> AppError:
    """ERR-MENTOR-013: шаг, вопрос, дело или человек сейчас недоступны; причина — в логе."""
    logger.info(
        "mentor_welcome_unavailable", error_code=ERR_MENTOR_WELCOME_UNAVAILABLE, reason=reason
    )
    return AppError(
        code=ERR_MENTOR_WELCOME_UNAVAILABLE,
        message=f"Welcome training action is not available: {reason}",
        status_code=status_code,
    )


async def course_row(session: AsyncSession, *, lock: bool = False) -> MentorWelcomeCourse | None:
    """Строка курса; `lock` — загрузка и правка людей идут по одной."""
    query = select(MentorWelcomeCourse)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return cast("MentorWelcomeCourse | None", await session.scalar(query))


async def require_course(
    session: AsyncSession, *, lock: bool = False
) -> tuple[MentorWelcomeCourse, WelcomeCourse]:
    """Курс отеля; не загружен — ERR-MENTOR-012."""
    row = await course_row(session, lock=lock)
    if row is None:
        raise AppError(
            code=ERR_MENTOR_WELCOME_MISSING,
            message="Welcome course is not uploaded for this hotel",
            status_code=409,
        )
    return row, WelcomeCourse.model_validate(row.document)


async def get_welcome_course() -> WelcomeCourseRead | None:
    """Загруженный курс целиком — менеджеру; `None` — курса у отеля нет."""
    async with session_scope() as session:
        row = await course_row(session)
        return None if row is None else WelcomeCourseRead.model_validate(row, from_attributes=True)


@dataclass(frozen=True)
class LearnerCourse:
    """Курс глазами сотрудника: свои шаги и дела, прогресс, язык."""

    course: WelcomeCourse
    choice: TrackChoice
    row: MentorWelcomeLearner | None
    progress: dict[str, MentorWelcomeStep]
    language: LearnerLanguage
    # Ключи шагов и `WEEK_UNIT`, чей казахский текст проверен носителем (§8).
    checked: frozenset[str]
    steps: tuple[Step, ...] = field(init=False)
    tasks: tuple[WeekTask, ...] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "steps", self.course.steps_for(self.choice.tracks))
        object.__setattr__(self, "tasks", self.course.tasks_for(self.choice.tracks))

    def is_done(self, step: Step) -> bool:
        row = self.progress.get(step.key)
        return row is not None and row.completed_at is not None

    @property
    def steps_done(self) -> bool:
        """Все свои шаги пройдены. Дорожка не выбрана — своих шагов ещё не знаем; шагов нет —
        проходить было нечего, и курс не пройден."""
        done = bool(self.steps) and all(self.is_done(step) for step in self.steps)
        return done and not self.choice.ask

    def in_kazakh(self, unit: str) -> bool:
        return self.language is LearnerLanguage.KK and unit in self.checked

    def title(self, step: Step) -> str:
        return (self.in_kazakh(step.key) and step.title_kk) or step.title

    def step(self, key: str) -> Step:
        """Свой шаг по ключу; чужой дорожки или нет в курсе — ERR-MENTOR-013."""
        for step in self.steps:
            if step.key == key:
                return step
        raise unavailable("no_such_step", status_code=404)


async def load_learner(session: AsyncSession, learner: WelcomeLearner) -> LearnerCourse:
    _, course = await require_course(session)
    row = await learner_row(session, learner.user_id)
    # `populate_existing`: шаг той же транзакции записан upsert'ом мимо объектов сессии.
    progress = await session.scalars(
        select(MentorWelcomeStep)
        .where(MentorWelcomeStep.user_id == learner.user_id)
        .execution_options(populate_existing=True)
    )
    language = await session.scalar(
        select(MentorLearnerSettings.language).where(
            MentorLearnerSettings.user_id == learner.user_id
        )
    )
    return LearnerCourse(
        course=course,
        choice=resolve_tracks(
            course,
            chosen=None if row is None else row.tracks,
            service_keys=sorted(learner.service_keys),
        ),
        row=row,
        progress={step.step_key: step for step in progress},
        language=language or LearnerLanguage.RU,
        checked=await checked_units(session, course),
    )


async def learner_row(session: AsyncSession, user_id: uuid.UUID) -> MentorWelcomeLearner | None:
    query = select(MentorWelcomeLearner).where(MentorWelcomeLearner.user_id == user_id)
    query = query.execution_options(populate_existing=True)  # как `load_learner`
    return cast("MentorWelcomeLearner | None", await session.scalar(query))


async def checked_units(session: AsyncSession, course: WelcomeCourse) -> frozenset[str]:
    digests = course.pair_digests
    checks = await _checks(session, list(digests.values()))
    return frozenset(unit for unit, digest in digests.items() if digest in checks)


async def upsert_learner(session: AsyncSession, user_id: uuid.UUID, **values: object) -> None:
    """Записать поля строки сотрудника; строки ещё нет — завести."""
    await session.execute(
        insert(MentorWelcomeLearner)
        .values(id=uuid.uuid4(), user_id=user_id, **values)
        .on_conflict_do_update(
            constraint="uq_mentor_welcome_learners_tenant_id_user_id", set_=values
        )
    )


async def settle_passed(session: AsyncSession, learner: WelcomeLearner) -> None:
    """Отметить курс пройденным, если пройдены все свои шаги и сдан тест (§5). Раз пройден —
    пройден: новая редакция и смена дорожки отметку не снимают."""
    mine = await load_learner(session, learner)
    if not mine.steps_done or (mine.row is not None and mine.row.passed_at is not None):
        return
    if questions_of(mine.steps) and not await has_passed_test(session, learner.user_id):
        return
    await upsert_learner(session, learner.user_id, passed_at=utc_now())
    logger.info("mentor_welcome_passed", user_id=str(learner.user_id))


async def has_passed_test(session: AsyncSession, user_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(MentorWelcomeAttempt.id)
        .where(MentorWelcomeAttempt.user_id == user_id, MentorWelcomeAttempt.passed.is_(True))
        .limit(1)
    )
    return found is not None
