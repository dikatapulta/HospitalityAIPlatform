"""Welcome-тренинг сотрудника (spec 0118 §5, §11): флаг, режим новичка и контекст экранов.

Модели здесь нет, поэтому раздел живёт на своём флаге отеля (`TenantConfig.mentor_welcome_enabled`)
и отметки согласия не ждёт. Внутри «Наставника» он вкладкой, без «Наставника» — своим пунктом меню
(`shell.nav_items`).

Режим новичка — слово основателя 28.12.2026: пока курс назначен и не пройден, вход ведёт на свой
шаг (`entry_path`), а «Обзор» начинается карточкой «Продолжить обучение» (`home_card`). Кабинет при
этом открыт целиком: меню и сигнал — на каждом экране тренинга, а ссылка из уведомления ведёт
прямо на заявку или записку — её режим не трогает. Прошёл — режим выключился сам.

Данные — модуль `mentor`, слова — `welcome_words.py`, маршруты — `welcome_pages.py`, действия —
`welcome_api.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from fastapi import HTTPException

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform import cabinet_sections, staff_auth
from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.humanize import plural
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import queue, welcome_words

NAV_TITLE: Final = "Welcome-тренинг"
START_TITLE: Final = "Начать обучение"
CONTINUE_TITLE: Final = "Продолжить обучение"
# Контекст без даты членства собран не из базы — такой сотрудник не новичок.
LONG_AGO: Final = datetime(2000, 1, 1, tzinfo=UTC)

_Status = mentor_api.StepStatus


def section_on(config: TenantConfig | None) -> bool:
    """Раздел включён у отеля; отель без конфига — нет."""
    return config is not None and config.mentor_welcome_enabled


def is_open(config: TenantConfig | None) -> bool:
    """Включён и не закрыт набором разделов отеля (spec 0087)."""
    return section_on(config) and cabinet_sections.is_open(config, CabinetSection.WELCOME)


async def require_section(staff: StaffContext) -> TenantConfig:
    """Конфиг отеля с включённым разделом; выключен — 404, как неизвестный адрес."""
    config = await queue.tenant_config(staff)
    if config is None or not section_on(config):
        raise HTTPException(status_code=404)
    return config


def base_path(tenant_slug: str) -> str:
    return f"/staff/{tenant_slug}/welcome"


def learner_of(staff: StaffContext) -> mentor_api.WelcomeLearner:
    return mentor_api.WelcomeLearner(
        user_id=staff.user_id,
        service_keys=staff.service_keys,
        joined_at=staff.joined_at or LONG_AGO,
    )


# ---------------------------------------------------------------------------
# Режим новичка
# ---------------------------------------------------------------------------


async def is_due(staff: StaffContext, config: TenantConfig | None) -> bool:
    """Идёт ли у сотрудника режим новичка: раздел открыт, курс назначен и не пройден. У оператора
    платформы его нет: он заходит в отель работать, а не учиться."""
    if not is_open(config) or staff.is_platform_admin:
        return False
    return await mentor_api.is_welcome_due(learner_of(staff))


async def entry_path(staff: StaffContext, *, usual: str | None = None) -> str:
    """Куда ведёт вход в кабинет: новичка — туда, где он остановился, остальных — на «Обзор»
    или `usual`. Контекст отеля ставит сама: у дверей входа его ещё нет."""
    with tenant_context(staff.tenant_id):
        if await is_due(staff, await queue.tenant_config(staff)):
            return f"{base_path(staff.tenant_slug)}/now"
    return usual or f"/staff/{staff.tenant_slug}"


async def login_path(session_token: str, tenant_slug: str, *, next_path: str | None = None) -> str:
    """Куда ведёт свежий вход — формой или новым паролем: туда, откуда увёл на вход (`next_path`,
    проверен `browser.safe_next`), иначе `entry_path`. Рабочее важнее режима новичка (§5)."""
    active = await staff_auth.resolve_staff_session(session_token)
    staff = await staff_auth.load_staff_context(active, tenant_slug) if active else None
    if staff is None:
        # Членства в отеле входа нет, в другом есть (#1943): `/staff/` ведёт в свой кабинет
        # или к выбору; нет нигде — «Нет доступа» этого отеля, без петли через `/staff/`.
        elsewhere = await staff_auth.list_memberships(active.user_id) if active else []
        return "/staff/" if elsewhere else f"/staff/{tenant_slug}"
    return next_path or await entry_path(staff)


async def home_card(staff: StaffContext, config: TenantConfig | None) -> dict[str, str] | None:
    """Первая карточка «Обзора», пока идёт режим новичка; прошёл — `None`."""
    if not await is_due(staff, config):
        return None
    course = await mentor_api.read_welcome(learner_of(staff))
    if course is None:
        return None
    total = len(course.steps)
    current = _current(course)
    if course.started_at is None:
        progress = f"{total} {plural(total, 'шаг', 'шага', 'шагов')}"
    elif current is not None:
        progress = f"шаг\u00a0{current.number}\u00a0из\u00a0{total}"
    elif course.ask_track:
        progress = "остался вопрос, где вы работаете"
    elif course.test.question_count and not course.test.passed:
        progress = "осталась проверка"
    else:
        # Отметку «пройден» ставит открытие тренинга: курс сменился после последнего входа.
        progress = "всё пройдено"
    return {
        "href": f"{base_path(staff.tenant_slug)}/now",
        "title": START_TITLE if course.started_at is None else CONTINUE_TITLE,
        "progress": progress,
        "name": current.title if current is not None else "",
    }


async def now_path(staff: StaffContext) -> str:
    """Где сотрудник остановился: начало, карточка шага, проверка; пройдено — список шагов."""
    base = base_path(staff.tenant_slug)
    course = await mentor_api.read_welcome(learner_of(staff))
    if course is None:
        return base
    if course.started_at is None or course.ask_track:
        return f"{base}/start"
    return _onward(base, course)


def _onward(base: str, course: mentor_api.WelcomeRead) -> str:
    current = _current(course)
    if current is not None:
        return step_href(base, current)
    return f"{base}/test" if course.test.open and not course.test.passed else base


def _index(course: mentor_api.WelcomeRead, step_key: str) -> int:
    """Номер шага в курсе. Курс и шаг читаются порознь: новая редакция, загруженная между двумя
    чтениями, убирает или добавляет шаг — тогда «шага нет» (ERR-MENTOR-013, 404), как у шага
    чужой дорожки, а не 500."""
    keys = [state.key for state in course.steps]
    if step_key not in keys:
        raise AppError(
            code=mentor_api.ERR_MENTOR_WELCOME_UNAVAILABLE,
            message="Welcome training action is not available: no_such_step",
            status_code=404,
        )
    return keys.index(step_key)


def _current(course: mentor_api.WelcomeRead) -> mentor_api.WelcomeStepState | None:
    return next((step for step in course.steps if step.status is _Status.CURRENT), None)


def step_href(base: str, step: mentor_api.WelcomeStepState) -> str:
    """Адрес шага; начатый — сразу на карточку, где остановился."""
    anchor = f"#card-{step.card + 1}" if step.status is not _Status.DONE and step.card else ""
    return f"{base}/steps/{step.key}{anchor}"


# ---------------------------------------------------------------------------
# Экраны
# ---------------------------------------------------------------------------


async def start_context(staff: StaffContext) -> dict[str, Any]:
    """«Начало»: приветствие и, если у курса есть дорожки, — кем и где работает."""
    course = await mentor_api.open_welcome(learner_of(staff))
    base = base_path(staff.tenant_slug)
    words = welcome_words.WORDS[course.language]
    options = [
        {
            "value": option.name,
            "label": option.label,
            "place": option.place,
            "photo": photo_href(base, option.photo_file_id),
            "on": option.name in course.tracks,
        }
        for option in course.track_options
    ]
    jobs = [option for option in options if not option["place"]]
    places = [option for option in options if option["place"]]
    return {
        **_frame(staff, course),
        "photo": photo_href(base, course.photo_file_id),
        "greeting": course.greeting or words["greeting"],
        "groups": [
            {
                "name": name,
                "question": words[f"{name}_question"],
                "other": words[f"{name}_other"],
                "missing": words[f"{name}_missing"],
                "options": group,
                # Спрашивать не о чем, а дорожки нет — отмечено «Другая работа», а не пусто.
                "other_on": not course.ask_track and not any(option["on"] for option in group),
            }
            for name, group in (("job", jobs), ("place", places))
            if group
        ],
        "onward": _onward(base, course),
    }


async def course_context(staff: StaffContext) -> dict[str, Any]:
    """Список шагов, проверка и первая неделя — страница, куда возвращаются и после тренинга."""
    learner = learner_of(staff)
    base = base_path(staff.tenant_slug)
    if await mentor_api.read_welcome(learner) is None:
        words = welcome_words.WORDS[welcome_words.RU]
        return {**_names(staff), "course": None, "words": words, "language": "ru"}
    course = await mentor_api.open_welcome(learner)
    labels = {option.name: option.label for option in course.track_options}
    return {
        **_frame(staff, course),
        "tracks": [labels.get(name, name) for name in course.tracks],
        "start_href": f"{base}/start" if course.track_options else None,
        "onward": None if course.passed_at else await now_path(staff),
        "test": _test_line(base, course),
        "week": _week_line(base, course),
    }


async def step_context(staff: StaffContext, step_key: str) -> dict[str, Any]:
    """Шаг: карточки подряд и кнопка с названием того, что дальше."""
    learner = learner_of(staff)
    base = base_path(staff.tenant_slug)
    course = await mentor_api.open_welcome(learner)
    step = await mentor_api.read_welcome_step(learner, step_key)
    index = _index(course, step_key)
    previous = course.steps[index - 1] if index else None
    return {
        **_frame(staff, course, current=step_key),
        "step": step,
        "step_language": step.language.value,
        "photos": f"{base}/photos",
        "step_api": f"{_api(staff)}/steps/{step_key}",
        "back_href": f"{base}/steps/{previous.key}" if previous else base,
        "onward": after_step(staff, course, step_key),
    }


def after_step(
    staff: StaffContext, course: mentor_api.WelcomeRead, step_key: str
) -> dict[str, str]:
    """Что за этим шагом: следующий по порядку, за последним — пропущенный, проверка, первая
    неделя, список шагов. Дорожка не названа — сначала вопрос о ней."""
    base = base_path(staff.tenant_slug)
    words = welcome_words.WORDS[course.language]
    later = course.steps[_index(course, step_key) + 1 :]
    skipped = [s for s in course.steps if s.key != step_key and s.status is not _Status.DONE]
    if step := next(iter(later or skipped), None):
        return {"href": step_href(base, step), "title": step.title}
    if course.ask_track:
        question = "place_question" if course.tracks else "job_question"
        return {"href": f"{base}/start", "title": words[question]}
    if course.test.question_count and not course.test.passed:
        return {"href": f"{base}/test", "title": words["test"]}
    if course.tasks:
        return {"href": f"{base}/week", "title": words["week"]}
    return {"href": base, "title": words["steps"]}


async def test_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """«Проверь себя»: ход ведёт `static/welcome_test.js`, вопросы отдаёт действие."""
    course = await mentor_api.open_welcome(learner_of(staff))
    words = welcome_words.WORDS[course.language]
    test = course.test
    base = base_path(staff.tenant_slug)
    return {
        **_frame(staff, course),
        "test": test,
        "intro": words["test_intro"].format(
            questions=welcome_words.questions(test.question_count, course.language),
            percent=config.mentor_welcome_pass_percent,
        ),
        "onward": await now_path(staff),
        "test_state": {
            "api": f"{_api(staff)}/test",
            "steps": f"{base}/steps",
            "words": {key: text for key, text in words.items() if key.startswith("test_")}
            | {"failed": words["failed"]},
        },
        "after_test": (
            {"href": f"{base}/week", "title": words["week"]}
            if course.tasks
            else {"href": base, "title": words["steps"]}
        ),
    }


async def week_context(staff: StaffContext) -> dict[str, Any]:
    """«Первая неделя»: дела по дням, без дня — в конце."""
    course = await mentor_api.open_welcome(learner_of(staff))
    words = welcome_words.WORDS[course.language]
    days = sorted({task.day for task in course.tasks if task.day is not None})
    groups = [(words["day"].format(n=day), day) for day in days]
    return {
        **_frame(staff, course),
        "task_api": f"{_api(staff)}/tasks",
        "days": [
            {"title": title, "tasks": [task for task in course.tasks if task.day == day]}
            for title, day in [*groups, (words["any_day"] if days else "", None)]
            if any(task.day == day for task in course.tasks)
        ],
    }


def photo_href(base: str, file_id: uuid.UUID | None) -> str | None:
    return None if file_id is None else f"{base}/photos/{file_id}"


def _names(staff: StaffContext) -> dict[str, Any]:
    return {
        "tenant_name": staff.tenant_name,
        "tenant_slug": staff.tenant_slug,
        "home_href": f"/staff/{staff.tenant_slug}",
        "base": base_path(staff.tenant_slug),
    }


def _api(staff: StaffContext) -> str:
    return f"/staff/{staff.tenant_slug}/api/welcome"


def _frame(
    staff: StaffContext, course: mentor_api.WelcomeRead, *, current: str | None = None
) -> dict[str, Any]:
    """Общее экранов: слова, ход по шагам, язык."""
    base = base_path(staff.tenant_slug)
    words: Mapping[str, str] = welcome_words.WORDS[course.language]
    return {
        **_names(staff),
        "course": course,
        "words": words,
        "api": _api(staff),
        "language": course.language.value,
        "languages": (
            [
                {"key": key.value, "name": name, "on": key is course.language}
                for key, name in (
                    (welcome_words.RU, "Русский"),
                    (welcome_words.KK, "Қазақша"),
                )
            ]
            if course.offers_kazakh
            else []
        ),
        "steps": [
            {
                "title": step.title,
                "href": step_href(base, step),
                "number": step.number,
                "done": step.status is _Status.DONE,
                "updated": step.updated,
                "current": step.key == current,
            }
            for step in course.steps
        ],
    }


def _test_line(base: str, course: mentor_api.WelcomeRead) -> dict[str, Any] | None:
    words = welcome_words.WORDS[course.language]
    test = course.test
    if not test.question_count:
        return None
    if test.passed:
        note = words["test_passed"]
    elif not test.open:
        note = words["test_locked"]
    elif test.last_percent is not None:
        note = words["test_failed"].format(percent=test.last_percent)
    else:
        note = welcome_words.questions(test.question_count, course.language)
    return {
        "href": f"{base}/test" if test.open and not test.passed else None,
        "note": note,
        "done": test.passed,
    }


def _week_line(base: str, course: mentor_api.WelcomeRead) -> dict[str, Any] | None:
    if not course.tasks:
        return None
    done = sum(task.done_at is not None for task in course.tasks)
    total = len(course.tasks)
    note = welcome_words.WORDS[course.language]["week_done"].format(done=done, total=total)
    return {"href": f"{base}/week", "note": note, "done": done == total}
