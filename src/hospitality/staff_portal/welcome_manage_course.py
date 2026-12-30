"""Курс Welcome-тренинга глазами менеджера (spec 0118 §3, §8–9, §13): загрузка, люди, перевод.

Архив и его ошибки проверяет модуль `mentor`; здесь — что загружено сейчас, слова к итогу загрузки,
кто стоит на карточках «Люди» и лист перевода носителю языка. Только менеджеру. Вид листа, печать
и кнопки — те же, что у перевода кодекса (`mentor_translation.css`, `mentor_translation.js`).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Final

from hospitality.modules.mentor import api as mentor_api
from hospitality.platform import staff_team
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import MembershipStatus, UserStatus
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.staff_portal import mentor_translation, welcome
from hospitality.staff_portal.welcome_manage import TEXTS, frame

LineRole = mentor_api.LineRole

# Ответы загрузки (`static/welcome_manage.js`); ошибку архива с файлом и строкой пишет модуль.
UPLOAD_TEXTS: Final = {
    **TEXTS,
    "no_file": "Выберите архив курса — файл .zip.",
    "loading": "Загружаем и проверяем. Много фото — до пары минут, не закрывайте страницу.",
    # Прокси рвёт долгий ответ, а загрузка на сервере доходит до конца.
    "no_answer": (
        "Ответа нет, но курс мог загрузиться. Подождите минуту, обновите страницу и посмотрите "
        "номер редакции."
    ),
    "replaced": (
        "Пока шла загрузка, курс заменил другой менеджер. Обновите страницу, посмотрите, чей курс "
        "сейчас нужен, и загрузите ещё раз."
    ),
    "uploaded": (
        "Курс загружен, редакция {edition}. Шагов: {steps}, вопросов: {questions}, дел: {tasks}."
    ),
    "kept": "Как в кабинете, а не как в архиве, остались на «Людях»: {names}.",
    "lost": (
        "Правка кабинета пропала — такой должности в новом курсе нет: {names}. Проверьте вкладку "
        "«Люди»: если должность переименовали, имя и фото там снова из архива."
    ),
    "unused": "Лежали в архиве, но курс их не называет: {names}.",
    "show": "Показать курс",
}
PERSON_TEXTS: Final = {
    **TEXTS,
    "name": "Впишите имя, до 120 знаков. Человек больше не работает — нажмите «Убрать».",
    "clear_confirm": (
        "Убрать имя и фото? Должность останется. Фото удалится сразу, и следующая загрузка курса "
        "его не вернёт."
    ),
}
ACCOUNT_OFF: Final = "Учётка с таким именем отключена — проверьте, работает ли человек."
ROLE_NOTES: Final = {
    LineRole.COURSE: "Название курса",
    LineRole.GREETING: "Приветствие",
    LineRole.TRACK: "Кем работает",
    LineRole.PLACE: "Где работает",
    LineRole.STEP: "Название шага",
    LineRole.CARD: "Карточка",
    LineRole.REMEMBER: "Запомните",
    LineRole.BAN: "Нельзя",
    LineRole.ALLOWED: "Можно",
    LineRole.DENIED: "Нельзя",
    LineRole.QUESTION: "Вопрос",
    LineRole.RIGHT: "Верный ответ",
    LineRole.WRONG: "Неверный ответ",
    LineRole.WHY: "Почему",
}
TRANSLATION_INTRO: Final = (
    "Русский и казахский текст рядом. Распечатайте лист и отдайте носителю языка: он сверит смысл, "
    "числа и запреты и подпишет. Потом отметьте по листу каждый проверенный шаг. До отметки "
    "новичок видит этот шаг по-русски."
)
TRANSLATION_TEXTS: Final = {
    **mentor_translation.TEXTS,
    "changed": (
        "Курс обновился, пока страница была открыта. Обновите страницу и сверьте код шага с листом."
    ),
    "partial": "Переведено не всё: допишите «Қазақша» в файле курса и загрузите архив ещё раз.",
}


async def course_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Что загружено сейчас и форма загрузки."""
    context = frame(staff, "course")
    context["manage_state"]["texts"] = UPLOAD_TEXTS
    stored = await mentor_api.get_welcome_course()
    if stored is None:
        return {**context, "course": None}
    course = stored.course
    names = {
        member.user_id: member.display_name
        for member in await staff_team.list_tenant_members(staff.tenant_id)
    }
    author = names.get(stored.uploaded_by_user_id) if stored.uploaded_by_user_id else None
    uploaded = f"{stored.uploaded_at.astimezone(config.tzinfo):%d.%m.%Y %H:%M}"
    return {
        **context,
        "course": course,
        "edition": stored.edition,
        "uploaded": f"{uploaded}, {author}" if author else uploaded,
        "steps": [
            {
                "title": step.title,
                "audience": ", ".join(step.tracks) or "всем",
                "cards": len(step.cards),
                "questions": len(step.questions),
            }
            for step in course.steps
        ],
        "question_count": sum(len(step.questions) for step in course.steps),
        "pass_percent": config.mentor_welcome_pass_percent,
    }


async def people_context(staff: StaffContext) -> dict[str, Any]:
    """Кто стоит на карточках «Люди»: по шагам, с формой «имя и фото» у каждого места."""
    context = frame(staff, "people")
    context["manage_state"]["texts"] = PERSON_TEXTS
    stored = await mentor_api.get_welcome_course()
    if stored is None:
        return {**context, "course": None}
    off = _switched_off_names(await staff_team.list_tenant_members(staff.tenant_id))
    titles = {step.key: step.title for step in stored.course.steps}
    groups: list[dict[str, Any]] = []
    for person in await mentor_api.list_welcome_people():
        title = titles.get(person.step_key, "")
        if not groups or groups[-1]["title"] != title:
            groups.append({"title": title, "people": []})
        groups[-1]["people"].append(
            {
                "id": str(person.id),
                "position": person.position,
                "full_name": person.full_name,
                "photo_file_id": person.photo_file_id,
                "edited": person.edited,
                "warning": ACCOUNT_OFF if _name_key(person.full_name) in off else "",
            }
        )
    return {
        **context,
        "course": stored.course,
        "groups": groups,
        "photos": f"{welcome.base_path(staff.tenant_slug)}/photos",
    }


def _name_key(name: str | None) -> frozenset[str]:
    """«Примерова Анна» и «Анна Примерова» — один человек; имени нет — пусто."""
    return frozenset((name or "").casefold().split())


def _switched_off_names(members: Iterable[staff_team.TenantMemberView]) -> set[frozenset[str]]:
    """Имена отключённых учёток, у которых нет действующей тёзки: с карточкой учётка не связана,
    поэтому сверяется имя (spec 0118 §9)."""
    active: set[frozenset[str]] = set()
    off: set[frozenset[str]] = set()
    for member in members:
        works = (
            member.membership_status is MembershipStatus.ACTIVE
            and member.user_status is UserStatus.ACTIVE
        )
        (active if works else off).add(_name_key(member.display_name))
    return off - active


async def translation_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Лист перевода: каждая строка, которую прочитает новичок, — по-русски и по-казахски."""
    context: dict[str, Any] = {**frame(staff, "translation"), "course": None, "units": []}
    if await mentor_api.get_welcome_course() is None:
        return context
    units = [_unit(unit) for unit in await mentor_api.welcome_translations()]
    return {
        **context,
        "course": True,
        "units": units,
        "translation_intro": TRANSLATION_INTRO,
        "translation_texts": TRANSLATION_TEXTS,
        "summary": (
            f"Проверено {sum(unit['state'] == 'checked' for unit in units)} из {len(units)}, "
            f"ждут проверки {sum(unit['state'] == 'pending' for unit in units)}, "
            f"переведены не целиком {sum(unit['state'] == 'partial' for unit in units)}"
        ),
        "today": f"{utc_now().astimezone(config.tzinfo).date():%Y-%m-%d}",
        "translation_state": {
            "endpoint": f"{context['manage_state']['api']}/translation",
            "key": "unit",
            "texts": {
                name: TRANSLATION_TEXTS[name] for name in ("changed", "fill", "future", "failed")
            },
        },
    }


def _unit(unit: mentor_api.WelcomeTranslation) -> dict[str, Any]:
    check = unit.check
    state = "partial" if unit.digest is None else "pending" if check is None else "checked"
    return {
        "key": unit.unit,
        "title": unit.title,
        "digest": unit.digest or "",
        "state": state,
        "code": TRANSLATION_TEXTS["code"].format(code=unit.code) if unit.digest else "",
        "numbers_differ": unit.numbers_differ,
        "lines": [
            {
                "role": line.role.value,
                "note": ROLE_NOTES.get(line.role, ""),
                "ru": line.ru,
                "kk": line.kk,
            }
            for line in unit.lines
        ],
        "checked": (
            TRANSLATION_TEXTS["checked"].format(
                date=f"{check.checked_on:%d.%m.%Y}", title=check.checker_title
            )
            if check is not None
            else ""
        ),
    }
