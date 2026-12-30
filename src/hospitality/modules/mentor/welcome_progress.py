"""Welcome-тренинг сотрудника: кому показывать, свои шаги, где остановился (spec 0118 §4–6).

Прогресс — строки по ключам шагов: новая редакция ничего не обнуляет. Отпечаток прочитанного
присылает страница: шаг могли заменить, пока она была открыта, и тогда он честно помечается
«обновился». Записи повторяемы (P-8): на слабом интернете страница шлёт их ещё раз.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection, Mapping
from datetime import datetime

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.models import LearnerLanguage
from hospitality.modules.mentor.welcome_course import (
    START_UNIT,
    WEEK_UNIT,
    Step,
    questions_of,
)
from hospitality.modules.mentor.welcome_models import (
    MentorWelcomeAttempt,
    MentorWelcomeCourse,
    MentorWelcomePerson,
    MentorWelcomeStep,
    MentorWelcomeTask,
)
from hospitality.modules.mentor.welcome_schemas import (
    StepStatus,
    WelcomeLearner,
    WelcomeRead,
    WelcomeStepRead,
    WelcomeStepState,
    WelcomeTaskState,
    WelcomeTestState,
    WelcomeTrackOption,
)
from hospitality.modules.mentor.welcome_show import course_images, photo_of, show_cards
from hospitality.modules.mentor.welcome_store import (
    LearnerCourse,
    course_row,
    learner_row,
    load_learner,
    require_course,
    settle_passed,
    unavailable,
    upsert_learner,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_DIGEST = re.compile(r"^[0-9a-f]{64}$")


def is_newcomer(
    learner: WelcomeLearner, *, assigned: bool | None, joined_since: datetime | None
) -> bool:
    """Показывать ли курс первым (§5): решение менеджера сильнее даты."""
    if assigned is not None:
        return assigned
    return joined_since is not None and learner.joined_at >= joined_since


async def is_welcome_due(learner: WelcomeLearner) -> bool:
    """Ставить ли курс первым на «Главной»: новичок или назначен, и ещё не пройден."""
    async with session_scope() as session:
        # Только дата: «Главную» открывают часто, а курс целиком — десятки килобайт.
        course = (
            await session.execute(select(MentorWelcomeCourse.show_to_joined_since))
        ).one_or_none()
        if course is None:
            return False
        row = await learner_row(session, learner.user_id)
    if row is not None and row.passed_at is not None:
        return False
    return is_newcomer(
        learner,
        assigned=None if row is None else row.assigned,
        joined_since=course.show_to_joined_since,
    )


async def set_welcome_newcomers_since(moment: datetime | None) -> None:
    """«Показывать новым с …»; `None` — только тем, кому назначили."""
    async with session_scope() as session:
        row, _ = await require_course(session, lock=True)
        row.show_to_joined_since = moment
    logger.info("mentor_welcome_newcomers_since_set", enabled=moment is not None)


async def assign_welcome(
    user_ids: Collection[uuid.UUID],
    *,
    assigned: bool,
    tracks: Collection[str] | None = None,
    actor_user_id: uuid.UUID,
) -> None:
    """Назначить курс или снять (`assigned=False`). `tracks` — дорожки; `None` — не менять."""
    async with session_scope() as session:
        values: dict[str, object] = {"assigned": assigned}
        if tracks is not None:
            values["tracks"] = await _known_tracks(session, tracks)
        for user_id in user_ids:
            await upsert_learner(session, user_id, **values)
    logger.info(
        "mentor_welcome_assigned",
        assigned=assigned,
        learners=len(user_ids),
        actor_user_id=str(actor_user_id),
    )


async def choose_welcome_tracks(learner: WelcomeLearner, tracks: Collection[str]) -> WelcomeRead:
    """Ответ новичка на «Где вы работаете?»; пусто — ни на одной дорожке."""
    async with session_scope() as session:
        chosen = await _known_tracks(session, tracks)
        await upsert_learner(session, learner.user_id, tracks=chosen)
        await settle_passed(session, learner)
        return await _read(session, learner)


async def read_welcome(learner: WelcomeLearner) -> WelcomeRead | None:
    """Курс сотрудника без отметок — «Главной» и переходу при входе; курса нет — `None`."""
    async with session_scope() as session:
        return None if await course_row(session) is None else await _read(session, learner)


async def open_welcome(learner: WelcomeLearner) -> WelcomeRead:
    """Курс сотрудника; первое открытие отмечает «начат». Курса нет — ERR-MENTOR-012."""
    async with session_scope() as session:
        await require_course(session)
        row = await learner_row(session, learner.user_id)
        if row is None or row.started_at is None:
            await upsert_learner(session, learner.user_id, started_at=utc_now())
        # Новая редакция или менеджер могли убрать последний непройденный шаг.
        await settle_passed(session, learner)
        return await _read(session, learner)


async def read_welcome_step(learner: WelcomeLearner, step_key: str) -> WelcomeStepRead:
    """Шаг целиком на языке сотрудника; не его дорожки — ERR-MENTOR-013 (404)."""
    async with session_scope() as session:
        mine = await load_learner(session, learner)
        step = mine.step(step_key)
        images = await course_images(session)
        people = {
            row.position: row
            for row in await session.scalars(
                select(MentorWelcomePerson).where(MentorWelcomePerson.step_key == step_key)
            )
        }
    kazakh = mine.in_kazakh(step_key)
    state = next(state for state in step_states(mine) if state.key == step_key)
    return WelcomeStepRead(
        state=state,
        language=LearnerLanguage.KK if kazakh else LearnerLanguage.RU,
        in_russian_note=mine.language is LearnerLanguage.KK and not kazakh,
        digest=step.digest,
        cards=show_cards(step, images, people, mine.choice.tracks, kazakh=kazakh),
    )


async def save_welcome_card(
    learner: WelcomeLearner, step_key: str, *, card: int, digest: str
) -> None:
    """Запомнить, где остановился. Назад по тому же тексту место не двигается; сменился текст —
    место с этой страницы. У пройденного шага место не пишется."""
    async with session_scope() as session:
        step = (await load_learner(session, learner)).step(step_key)
        statement = _step_insert(learner.user_id, step, card=card, digest=digest)
        new = statement.excluded
        same_text = MentorWelcomeStep.step_digest == new.step_digest
        await session.execute(
            statement.on_conflict_do_update(
                constraint="uq_mentor_welcome_steps_tenant_id_user_id_step_key",
                set_={
                    "card": case(
                        (same_text, func.greatest(MentorWelcomeStep.card, new.card)), else_=new.card
                    ),
                    "step_digest": new.step_digest,
                },
                where=MentorWelcomeStep.completed_at.is_(None),
            )
        )


async def finish_welcome_step(
    learner: WelcomeLearner, step_key: str, *, digest: str
) -> WelcomeRead:
    """Шаг пройден: `digest` — текст, который прочитан. Повтор обновляет отпечаток, а не дату."""
    async with session_scope() as session:
        step = (await load_learner(session, learner)).step(step_key)
        last = len(step.cards) - 1
        statement = _step_insert(learner.user_id, step, card=last, digest=digest, done=True)
        new = statement.excluded
        await session.execute(
            statement.on_conflict_do_update(
                constraint="uq_mentor_welcome_steps_tenant_id_user_id_step_key",
                set_={
                    "card": new.card,
                    "step_digest": new.step_digest,
                    "completed_at": func.coalesce(MentorWelcomeStep.completed_at, new.completed_at),
                },
            )
        )
        await settle_passed(session, learner)
        return await _read(session, learner)


def step_states(mine: LearnerCourse) -> tuple[WelcomeStepState, ...]:
    """Свои шаги по порядку: первый непройденный — «сейчас», место — в пределах карточек."""
    states: list[WelcomeStepState] = []
    current_found = False
    for number, step in enumerate(mine.steps, 1):
        row = mine.progress.get(step.key)
        if mine.is_done(step):
            status = StepStatus.DONE
        elif current_found:
            status = StepStatus.AHEAD
        else:
            status, current_found = StepStatus.CURRENT, True
        states.append(
            WelcomeStepState(
                key=step.key,
                number=number,
                title=mine.title(step),
                status=status,
                updated=status is StepStatus.DONE
                and row is not None
                and row.step_digest != step.digest,
                card=0 if row is None else min(row.card, len(step.cards) - 1),
                card_count=len(step.cards),
            )
        )
    return tuple(states)


def task_states(
    mine: LearnerCourse, marks: Mapping[str, MentorWelcomeTask]
) -> tuple[WelcomeTaskState, ...]:
    """Дела первой недели сотрудника по порядку курса; `marks` — его отметки по ключу дела."""
    in_kazakh = mine.in_kazakh(WEEK_UNIT)
    tasks: list[WelcomeTaskState] = []
    for task in mine.tasks:
        mark = marks.get(task.key)
        tasks.append(
            WelcomeTaskState(
                key=task.key,
                title=(in_kazakh and task.title_kk) or task.title,
                day=task.day,
                done_at=None if mark is None else mark.done_at,
                confirmed_at=None if mark is None else mark.confirmed_at,
                confirmed_by_user_id=None if mark is None else mark.confirmed_by_user_id,
            )
        )
    return tuple(tasks)


async def _read(session: AsyncSession, learner: WelcomeLearner) -> WelcomeRead:
    mine = await load_learner(session, learner)
    attempts = await session.execute(
        select(MentorWelcomeAttempt.percent, MentorWelcomeAttempt.passed)
        .where(
            MentorWelcomeAttempt.user_id == learner.user_id,
            MentorWelcomeAttempt.finished_at.is_not(None),
        )
        .order_by(MentorWelcomeAttempt.finished_at.desc())
    )
    results = [(percent, passed) for percent, passed in attempts]
    marks = {
        row.task_key: row
        for row in await session.scalars(
            select(MentorWelcomeTask).where(MentorWelcomeTask.user_id == learner.user_id)
        )
    }
    question_count = len(questions_of(mine.steps))
    images = await course_images(session)
    kazakh = mine.in_kazakh(START_UNIT)
    course = mine.course
    return WelcomeRead(
        title=(kazakh and course.title_kk) or course.title,
        greeting=(kazakh and course.greeting_kk) or course.greeting,
        photo_file_id=photo_of(images, mine.course.photo),
        language=mine.language,
        # Казахский мог быть выбран в «Наставнике»: без переключателя вернуться было бы нечем.
        offers_kazakh=bool(mine.checked) or mine.language is LearnerLanguage.KK,
        track_options=tuple(
            WelcomeTrackOption(
                name=track.name,
                label=(kazakh and track.name_kk) or track.name,
                place=track.place,
                photo_file_id=photo_of(images, track.photo),
            )
            for track in mine.course.tracks
        ),
        tracks=mine.choice.tracks,
        ask_track=mine.choice.ask,
        steps=step_states(mine),
        test=WelcomeTestState(
            question_count=question_count,
            open=question_count > 0 and mine.steps_done,
            passed=any(passed for _, passed in results),
            last_percent=results[0][0] if results else None,
        ),
        tasks=task_states(mine, marks),
        started_at=None if mine.row is None else mine.row.started_at,
        passed_at=None if mine.row is None else mine.row.passed_at,
    )


async def _known_tracks(session: AsyncSession, tracks: Collection[str]) -> list[str]:
    _, course = await require_course(session)
    if any(name not in course.track_names for name in tracks):
        raise unavailable("no_such_track")
    return [name for name in course.track_names if name in tracks]


def _step_insert(
    user_id: uuid.UUID, step: Step, *, card: int, digest: str, done: bool = False
) -> Insert:
    if not _DIGEST.match(digest) or not 0 <= card < len(step.cards):
        raise unavailable("bad_step_mark")
    return insert(MentorWelcomeStep).values(
        id=uuid.uuid4(),
        user_id=user_id,
        step_key=step.key,
        card=card,
        step_digest=digest,
        completed_at=utc_now() if done else None,
    )
