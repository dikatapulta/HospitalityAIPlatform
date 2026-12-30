"""Welcome-тренинг глазами менеджера и старшего (spec 0118 §5, §7, §13): новички и первая неделя.

Менеджеру — кто идёт по курсу, на каком шаге, сдана ли проверка, сколько дел ждёт подтверждения;
назначить, снять, поправить дорожку, поставить «Показывать новым с …». Старшему — только «Первая
неделя» сотрудников его служб: итоги проверки поимённо видит один менеджер, как у экзаменов.
Рейтинга и мест нет (§7).

Сотрудники — «Сотрудники» отеля без отключённых, стёртых и оператора платформы. Себя в «Первой
неделе» не видит никто: своё дело подтвердить нельзя. Курс, люди и перевод —
`welcome_manage_course.py`; страницы — `welcome_manage_pages.py`, действия —
`welcome_manage_api.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, tzinfo
from typing import Any, Final

from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform import staff_team
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import MembershipStatus, StaffRole, UserStatus
from hospitality.platform.staff_auth import ERR_AUTH_USER_NOT_FOUND, StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.humanize import plural
from hospitality.staff_portal import team, welcome

Member = staff_team.TenantMemberView
Summary = mentor_api.WelcomeLearnerSummary

# Тексты — вариант окна (docs/founder-review), пока раздел у отеля не включён.
TABS: Final = (
    ("newcomers", "", "Новички"),
    ("week", "/week", "Первая неделя"),
    ("course", "/course", "Курс"),
    ("people", "/people", "Люди"),
    ("translation", "/translation", "Перевод"),
)
_SENIOR_TABS: Final = frozenset({"week"})
MANAGE_TITLE: Final = "Новички и курс"
WEEK_TITLE: Final = "Первая неделя новичков"
TEXTS: Final = {
    "failed": "Не получилось — проверьте связь и попробуйте ещё раз.",
    "changed": "Пока страница была открыта, что-то изменилось. Обновите её и посмотрите ещё раз.",
    "nobody": "Отметьте хотя бы одного сотрудника.",
}


def manage_path(tenant_slug: str) -> str:
    return f"{welcome.base_path(tenant_slug)}/manage"


def frame(staff: StaffContext, tab: str) -> dict[str, Any]:
    """Общее вкладок: полоса (старшему — без неё: вкладка у него одна) и адрес действий."""
    path = manage_path(staff.tenant_slug)
    manager = staff.role_key is StaffRole.MANAGER
    return {
        "tenant_name": staff.tenant_name,
        "tenant_slug": staff.tenant_slug,
        "tab": tab,
        "tabs": [
            {"key": key, "title": title, "href": f"{path}{tail}"}
            for key, tail, title in TABS
            if manager or key in _SENIOR_TABS
        ],
        "training_href": welcome.base_path(staff.tenant_slug),
        "course_href": f"{path}/course" if manager else None,
        "manage_state": {
            "api": f"/staff/{staff.tenant_slug}/api/welcome/manage",
            "texts": TEXTS,
        },
    }


# ---------------------------------------------------------------------------
# Кого видно
# ---------------------------------------------------------------------------


def learner_of(member: Member) -> mentor_api.WelcomeLearner:
    return mentor_api.WelcomeLearner(
        user_id=member.user_id,
        service_keys=frozenset(member.service_keys),
        joined_at=member.joined_at or welcome.LONG_AGO,
    )


def _visible(staff: StaffContext, members: Sequence[Member]) -> list[Member]:
    """Действующие сотрудники, чей тренинг видит вошедший: менеджер — всех, старший — своих
    служб. Ресепшен прав не добавляет: это не заявки."""
    return [
        member
        for member in members
        if member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
        and not member.is_platform_admin
        and (
            staff.role_key is StaffRole.MANAGER
            or not staff.service_keys.isdisjoint(member.service_keys)
        )
    ]


async def require_learner(staff: StaffContext, user_id: uuid.UUID) -> mentor_api.WelcomeLearner:
    """Сотрудник, чьё дело вошедший вправе подтвердить; чужая служба, чужой отель и отключённая
    учётка — один и тот же 404."""
    [learner] = await require_learners(staff, [user_id])
    return learner


async def require_learners(
    staff: StaffContext, user_ids: Sequence[uuid.UUID]
) -> list[mentor_api.WelcomeLearner]:
    """Все названные — сотрудники этого отеля, видные вошедшему, иначе 404 ERR-AUTH-008: таблица
    прогресса ссылается на учётку, а не на членство, и чужую приняла бы."""
    members = _visible(staff, await staff_team.list_tenant_members(staff.tenant_id))
    known = {member.user_id: member for member in members}
    if any(user_id not in known for user_id in user_ids):
        raise AppError(
            code=ERR_AUTH_USER_NOT_FOUND,
            message="User is not an active member of this hotel or of your services",
            status_code=404,
        )
    return [learner_of(known[user_id]) for user_id in dict.fromkeys(user_ids)]


# ---------------------------------------------------------------------------
# «Новички»
# ---------------------------------------------------------------------------


def since_moment(day: date | None, zone: tzinfo) -> datetime | None:
    """«Показывать новым с …»: начало этого дня по часам отеля."""
    return None if day is None else datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)


def progress_line(summary: Summary, zone: tzinfo) -> str:
    """Где человек сейчас — одной строкой, без рода: «Ещё не начат», «Пройдено 2 из 9…»."""
    if summary.passed_at is not None:
        return f"Пройден {summary.passed_at.astimezone(zone):%d.%m.%Y}"
    if summary.started_at is None:
        return "Ещё не начат"
    if summary.current_step is not None:
        line = f"Пройдено {summary.steps_done} из {summary.step_count}"
        checked = " · проверка сдана" if summary.test_passed else ""
        return f"{line}, сейчас — «{summary.current_step}»{checked}"
    if summary.ask_track:
        return "Шаги пройдены, осталось ответить, кем и где работает"
    if summary.test_passed or not summary.question_count:
        # Отметку «пройден» ставит его следующий вход в тренинг (`WelcomeLearnerSummary`).
        return "Всё пройдено, отметка «пройден» — при следующем входе"
    if summary.attempt_count:
        count = summary.attempt_count
        return (
            f"Шаги пройдены, проверка не сдана — {count} "
            f"{plural(count, 'попытка', 'попытки', 'попыток')}"
        )
    return "Шаги пройдены, осталась проверка"


def week_line(summary: Summary) -> str:
    if not summary.tasks:
        return ""
    line = f"Первая неделя: отмечено {summary.tasks_done} из {len(summary.tasks)}"
    if summary.tasks_waiting:
        return f"{line}, ждёт подтверждения {summary.tasks_waiting}"
    return f"{line}, всё подтверждено" if summary.tasks_confirmed == len(summary.tasks) else line


def tracks_line(course: mentor_api.WelcomeCourse, summary: Summary) -> tuple[str, str]:
    """Чьи шаги видит сотрудник и чего о нём не знаем. Место, появившееся в новой редакции, у
    ответившего раньше не спрашивается — поэтому «место не указано» видно и у него (§4)."""
    if not course.tracks:
        return "", ""
    own = set(summary.tracks)
    has_job = any(not track.place and track.name in own for track in course.tracks)
    missing = []
    if summary.ask_track and not has_job and any(not track.place for track in course.tracks):
        missing.append("кем работает")
    places = [track.name for track in course.tracks if track.place]
    if places and own.isdisjoint(places) and (summary.ask_track or has_job):
        missing.append("место работы")
    shown = " · ".join(summary.tracks) or ("" if missing else "Только общие шаги")
    return shown, f"Не указано: {', '.join(missing)}" if missing else ""


async def newcomers_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Кто проходит, кто прошёл и кому назначить. Курса нет — `course: None`."""
    stored = await mentor_api.get_welcome_course()
    if stored is None:
        return {**frame(staff, "newcomers"), "course": None}
    zone = config.tzinfo
    members = _visible(staff, await staff_team.list_tenant_members(staff.tenant_id))
    names = await _service_names()
    summaries = await mentor_api.welcome_overview([learner_of(member) for member in members])
    groups: dict[str, list[dict[str, Any]]] = {"due": [], "passed": [], "rest": []}
    for member, summary in zip(members, summaries, strict=True):
        tracks, missing = tracks_line(stored.course, summary)
        group = "due" if summary.due else "passed" if summary.passed_at else "rest"
        groups[group].append(
            {
                "user_id": str(member.user_id),
                "name": member.display_name,
                "services": team.services_label(member.service_keys, names),
                "progress": progress_line(summary, zone),
                "started": summary.started_at is not None,
                "week": week_line(summary),
                "waiting": summary.tasks_waiting,
                "tracks": tracks,
                "missing": missing,
                "options": [
                    {"name": track.name, "place": track.place, "on": track.name in summary.tracks}
                    for track in stored.course.tracks
                ],
            }
        )
    since = stored.show_to_joined_since
    return {
        **frame(staff, "newcomers"),
        "course": stored.course,
        "groups": groups,
        "week_href": f"{manage_path(staff.tenant_slug)}/week",
        "since": "" if since is None else f"{since.astimezone(zone):%Y-%m-%d}",
    }


# ---------------------------------------------------------------------------
# «Первая неделя»
# ---------------------------------------------------------------------------


def _in_week(summary: Summary) -> bool:
    """Чья неделя идёт: курс назначен или пройден, либо дело уже отмечено. Кто просто заглянул
    в раздел, дел не ждёт."""
    going = summary.due or summary.passed_at is not None or summary.tasks_done > 0
    return bool(summary.tasks) and going


async def week_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Дела новичков: сверху — у кого есть что подтвердить; всё подтверждено — внизу."""
    context: dict[str, Any] = {**frame(staff, "week"), "course": None, "open": [], "finished": []}
    if await mentor_api.get_welcome_course() is None:
        return context
    everyone = await staff_team.list_tenant_members(staff.tenant_id)
    members = [member for member in _visible(staff, everyone) if member.user_id != staff.user_id]
    names = {member.user_id: member.display_name for member in everyone}
    services = await _service_names()
    rows = [
        {
            "user_id": str(member.user_id),
            "name": member.display_name,
            "services": team.services_label(member.service_keys, services),
            "waiting": summary.tasks_waiting,
            "finished": summary.tasks_confirmed == len(summary.tasks),
            "tasks": [_task(task, names, config.tzinfo) for task in summary.tasks],
        }
        for member, summary in zip(
            members,
            await mentor_api.welcome_overview([learner_of(member) for member in members]),
            strict=True,
        )
        if _in_week(summary)
    ]
    rows.sort(key=lambda row: not row["waiting"])  # внутри — прежний порядок, по имени
    return {
        **context,
        "course": True,
        "open": [row for row in rows if not row["finished"]],
        "finished": [row for row in rows if row["finished"]],
    }


def _task(
    task: mentor_api.WelcomeTaskState, names: Mapping[uuid.UUID, str], zone: tzinfo
) -> dict[str, Any]:
    if task.confirmed_at is not None:
        by = names.get(task.confirmed_by_user_id) if task.confirmed_by_user_id else None
        note = f"Подтверждено {task.confirmed_at.astimezone(zone):%d.%m}" + (
            f", {by}" if by else ""
        )
        state = "confirmed"
    elif task.done_at is not None:
        note, state = f"Отмечено {task.done_at.astimezone(zone):%d.%m}", "waiting"
    else:
        note, state = "Ещё не отмечено", "open"
    return {
        "key": task.key,
        "title": task.title,
        "day": None if task.day is None else f"День {task.day}",
        "note": note,
        "state": state,
    }


async def entry(staff: StaffContext) -> dict[str, str] | None:
    """Вход на эти экраны со списка шагов: менеджеру — «Новички и курс», старшему — «Первая
    неделя новичков»; сотруднику его нет."""
    if staff.role_key is StaffRole.STAFF:
        return None
    path = manage_path(staff.tenant_slug)
    manager = staff.role_key is StaffRole.MANAGER
    waiting = await _waiting(staff)
    return {
        "href": path if manager else f"{path}/week",
        "title": MANAGE_TITLE if manager else WEEK_TITLE,
        "note": f"Дел ждёт подтверждения: {waiting}" if waiting else "",
    }


async def home_line(staff: StaffContext, config: TenantConfig | None) -> dict[str, str] | None:
    """Строка «Обзора» старшему и менеджеру, пока дела первой недели ждут их подтверждения
    (§13): иначе о них узнают, только открыв тренинг. Ждать нечего — строки нет."""
    if staff.role_key is StaffRole.STAFF or not welcome.is_open(config):
        return None
    waiting = await _waiting(staff)
    if not waiting:
        return None
    return {
        "href": f"{manage_path(staff.tenant_slug)}/week",
        "title": WEEK_TITLE,
        "note": f"ждёт подтверждения: {waiting}",
    }


async def _waiting(staff: StaffContext) -> int:
    """Сколько дел первой недели ждёт подтверждения от вошедшего: своих в счёте нет."""
    if await mentor_api.get_welcome_course() is None:
        return 0
    members = _visible(staff, await staff_team.list_tenant_members(staff.tenant_id))
    others = [learner_of(member) for member in members if member.user_id != staff.user_id]
    summaries = await mentor_api.welcome_overview(others)
    return sum(summary.tasks_waiting for summary in summaries)


async def _service_names() -> dict[str, str]:
    return {category.key: category.name for category in await requests_api.list_categories()}
