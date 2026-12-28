"""Где новички в Welcome-тренинге — менеджеру и отделу кадров (spec 0118 §7): без рейтинга.

Сотрудников отдаёт кабинет («Сотрудники» отеля, без стёртых), как у «Итогов экзаменов».
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import select

from hospitality.modules.mentor.models import LearnerLanguage
from hospitality.modules.mentor.welcome_course import resolve_tracks
from hospitality.modules.mentor.welcome_models import (
    MentorWelcomeAttempt,
    MentorWelcomeLearner,
    MentorWelcomeStep,
    MentorWelcomeTask,
)
from hospitality.modules.mentor.welcome_progress import is_newcomer, step_states
from hospitality.modules.mentor.welcome_schemas import (
    StepStatus,
    WelcomeLearner,
    WelcomeLearnerSummary,
)
from hospitality.modules.mentor.welcome_store import LearnerCourse, require_course
from hospitality.shared.db import session_scope


async def welcome_overview(learners: Sequence[WelcomeLearner]) -> list[WelcomeLearnerSummary]:
    """Строка на каждого из `learners` в том же порядке. Курса нет — ERR-MENTOR-012."""
    ids = [learner.user_id for learner in learners]
    steps: dict[uuid.UUID, dict[str, MentorWelcomeStep]] = defaultdict(dict)
    attempts: dict[uuid.UUID, list[bool]] = defaultdict(list)
    tasks: dict[uuid.UUID, dict[str, bool]] = defaultdict(dict)
    async with session_scope() as session:
        row, course = await require_course(session)
        rows = {
            found.user_id: found
            for found in await session.scalars(
                select(MentorWelcomeLearner).where(MentorWelcomeLearner.user_id.in_(ids))
            )
        }
        for step in await session.scalars(
            select(MentorWelcomeStep).where(MentorWelcomeStep.user_id.in_(ids))
        ):
            steps[step.user_id][step.step_key] = step
        for user_id, passed in await session.execute(
            select(MentorWelcomeAttempt.user_id, MentorWelcomeAttempt.passed).where(
                MentorWelcomeAttempt.user_id.in_(ids), MentorWelcomeAttempt.passed.is_not(None)
            )
        ):
            attempts[user_id].append(bool(passed))
        for mark in await session.scalars(
            select(MentorWelcomeTask).where(MentorWelcomeTask.user_id.in_(ids))
        ):
            tasks[mark.user_id][mark.task_key] = mark.confirmed_at is not None
    result: list[WelcomeLearnerSummary] = []
    for learner in learners:
        found = rows.get(learner.user_id)
        mine = LearnerCourse(
            course=course,
            choice=resolve_tracks(
                course,
                chosen=None if found is None else found.tracks,
                service_keys=sorted(learner.service_keys),
            ),
            row=found,
            progress=steps[learner.user_id],
            language=LearnerLanguage.RU,  # менеджер читает по-русски
            checked=frozenset(),
        )
        states = step_states(mine)
        marks = [
            tasks[learner.user_id][task.key]
            for task in mine.tasks
            if task.key in tasks[learner.user_id]
        ]
        passed_at = None if found is None else found.passed_at
        newcomer = is_newcomer(
            learner,
            assigned=None if found is None else found.assigned,
            joined_since=row.show_to_joined_since,
        )
        result.append(
            WelcomeLearnerSummary(
                user_id=learner.user_id,
                due=newcomer and passed_at is None,
                started_at=None if found is None else found.started_at,
                tracks=mine.choice.tracks,
                ask_track=mine.choice.ask,
                steps_done=sum(state.status is StepStatus.DONE for state in states),
                step_count=len(states),
                current_step=next(
                    (state.title for state in states if state.status is StepStatus.CURRENT), None
                ),
                attempt_count=len(attempts[learner.user_id]),
                test_passed=any(attempts[learner.user_id]),
                passed_at=passed_at,
                task_count=len(mine.tasks),
                tasks_done=len(marks),
                tasks_confirmed=sum(marks),
            )
        )
    return result
