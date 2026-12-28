"""Прогресс новичка в Welcome-тренинге и строка менеджера (spec 0118 §4–6)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from hospitality.modules.mentor.api import (
    ERR_MENTOR_WELCOME_MISSING,
    ERR_MENTOR_WELCOME_UNAVAILABLE,
    StepStatus,
    assign_welcome,
    choose_welcome_tracks,
    delete_erased_staff_learning,
    finish_welcome_step,
    is_welcome_due,
    mark_welcome_task,
    open_welcome,
    read_welcome,
    read_welcome_step,
    save_welcome_card,
    set_welcome_newcomers_since,
    start_welcome_test,
    welcome_overview,
)
from hospitality.modules.mentor.tests.conftest import make_user
from hospitality.modules.mentor.tests.welcome_data import (
    COURSE,
    JOINED,
    newcomer,
    pass_steps,
    upload,
)
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Tenants = tuple[uuid.UUID, uuid.UUID]
# Без вопросов теста курс пройден сразу после шагов (§5).
NO_TEST = "\n".join(
    line
    for line in COURSE.split("\n")
    if not line.startswith(("### Тест.", "+ ", "- Ровно", "- Десять", "- Терпеть", "Почему"))
    and not line.startswith(("#### Қазақша. Қашан", "- Дәл", "Неге"))
)
SHARED = COURSE.replace("Дорожка: Кухня | Кухня", "Дорожка: Кухня | Ресторан")
DAY = timedelta(days=1)

pytestmark = pytest.mark.usefixtures("fake_file_storage")


async def test_newcomer_is_decided_by_date_and_manager_is_stronger(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        new, old = await newcomer("hall"), await newcomer("hall", joined_at=JOINED - 30 * DAY)
        manager = await make_user("Менеджер")
        assert not await is_welcome_due(new)  # курса нет
        await upload()
        assert not await is_welcome_due(new)  # даты нет — сам не показывается никому
        await set_welcome_newcomers_since(JOINED)
        assert await is_welcome_due(new) and not await is_welcome_due(old)
        await assign_welcome([old.user_id], assigned=True, actor_user_id=manager)
        await assign_welcome([new.user_id], assigned=False, actor_user_id=manager)
        assert await is_welcome_due(old) and not await is_welcome_due(new)
    with tenant_context(two_tenants[1]):
        assert not await is_welcome_due(old)


async def test_course_is_missing_until_uploaded(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        for call in (open_welcome(await newcomer()), welcome_overview([])):
            with pytest.raises(AppError) as raised:
                await call
            assert (raised.value.code, raised.value.status_code) == (
                ERR_MENTOR_WELCOME_MISSING,
                409,
            )


async def test_learner_sees_own_steps_and_returns_to_the_same_card(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        learner = await newcomer("hall")
        course = await open_welcome(learner)
        assert [(s.key, s.number, s.status) for s in course.steps] == [
            ("hotel", 1, StepStatus.CURRENT),
            ("hall", 2, StepStatus.AHEAD),
        ]
        assert (course.tracks, course.ask_track) == (("Зал",), False)
        assert [task.key for task in course.tasks] == ["uniform", "hall-tour"]
        assert (course.test.question_count, course.test.open) == (2, False)

        step = await read_welcome_step(learner, "hotel")
        for card in (1, 0):  # пролистал назад — место не теряется
            await save_welcome_card(learner, "hotel", card=card, digest=step.digest)
        assert (await open_welcome(learner)).steps[0].card == 1
        for _ in range(2):  # повтор запроса на слабом интернете
            course = await finish_welcome_step(learner, "hotel", digest=step.digest)
        assert [s.status for s in course.steps] == [StepStatus.DONE, StepStatus.CURRENT]
        await save_welcome_card(learner, "hotel", card=0, digest=step.digest)
        assert (await open_welcome(learner)).steps[0].card == 1  # пройденный шаг не сдвигается


async def test_foreign_step_and_bad_marks_are_refused(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        learner = await newcomer("hall")
        digest = (await read_welcome_step(learner, "hotel")).digest
        for call, status in (
            (read_welcome_step(learner, "kitchen"), 404),
            (finish_welcome_step(learner, "kitchen", digest=digest), 404),
            (save_welcome_card(learner, "hotel", card=2, digest=digest), 409),
            (save_welcome_card(learner, "hotel", card=-1, digest=digest), 409),
            (finish_welcome_step(learner, "hotel", digest="подделка"), 409),
            (choose_welcome_tracks(learner, ["Бар"]), 409),
        ):
            with pytest.raises(AppError) as raised:
                await call
            assert (raised.value.code, raised.value.status_code) == (
                ERR_MENTOR_WELCOME_UNAVAILABLE,
                status,
            )


async def test_track_is_asked_once_and_opens_own_steps(two_tenants: Tenants) -> None:
    """Зал и кухня — одна служба: до ответа видны только общие шаги, и тест закрыт (§4)."""
    with tenant_context(two_tenants[0]):
        await upload(SHARED)
        learner = await newcomer("hall")
        course = await pass_steps(learner, ["hotel"])
        assert course.ask_track and [o.name for o in course.track_options] == ["Зал", "Кухня"]
        assert [s.key for s in course.steps] == ["hotel"]
        assert not course.test.open and course.passed_at is None
        with pytest.raises(AppError):
            await start_welcome_test(learner, pass_percent=80)
        course = await choose_welcome_tracks(learner, ["Кухня"])
        assert [s.key for s in course.steps] == ["hotel", "kitchen"]
        assert not course.ask_track
        manager = await make_user("Менеджер")
        await assign_welcome(
            [learner.user_id], assigned=True, tracks=["Зал"], actor_user_id=manager
        )
        assert [s.key for s in (await open_welcome(learner)).steps] == ["hotel", "hall"]


async def test_new_edition_keeps_what_was_passed(two_tenants: Tenants) -> None:
    """Таблица §6: сменился текст — пометка, добавлен или убран шаг — пройденное цело."""
    with tenant_context(two_tenants[0]):
        await upload(NO_TEST)
        learner, late = await newcomer("hall"), await newcomer("hall")
        course = await pass_steps(learner, ["hotel", "hall"])
        assert course.passed_at is not None
        await pass_steps(late, ["hotel"])

        extra = "## Шаг. Новый\nКлюч: extra\n### Карточка. Новая\nТекст.\n## Первая неделя"
        await upload(
            NO_TEST.replace("Короткий текст.", "Новый текст.").replace("## Первая неделя", extra)
        )
        again = await open_welcome(learner)
        assert again.passed_at == course.passed_at
        assert [(s.key, s.status, s.updated) for s in again.steps] == [
            ("hotel", StepStatus.DONE, True),
            ("hall", StepStatus.DONE, False),
            ("extra", StepStatus.CURRENT, False),
        ]
        # Перечитал — пометка ушла; остановившийся на середине проходит и новый шаг.
        assert not (await pass_steps(learner, ["hotel"])).steps[0].updated
        assert (await pass_steps(late, ["hall"])).passed_at is None
        # Шаг убрали — дальше идти некуда: курс пройден при следующем открытии.
        await upload(NO_TEST)
        assert (await open_welcome(late)).passed_at is not None


async def test_card_of_a_changed_step_is_taken_from_the_new_text(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        learner = await newcomer("hall")
        old = (await read_welcome_step(learner, "hotel")).digest
        await save_welcome_card(learner, "hotel", card=1, digest=old)
        await upload(COURSE.replace("Короткий текст.", "Новый текст."))
        new = (await read_welcome_step(learner, "hotel")).digest
        await save_welcome_card(learner, "hotel", card=0, digest=new)
        assert (await open_welcome(learner)).steps[0].card == 0


async def test_manager_sees_where_everyone_is(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        await set_welcome_newcomers_since(JOINED)
        started, idle = await newcomer("hall"), await newcomer("kitchen")
        await open_welcome(started)
        await pass_steps(started, ["hotel"])
        await mark_welcome_task(started, "uniform", done=True)
        first, second = await welcome_overview([started, idle])
        assert first.user_id == started.user_id
        assert (first.due, first.steps_done, first.step_count) == (True, 1, 2)
        assert (first.current_step, first.tracks) == ("Зал", ("Зал",))
        assert (first.tasks_done, first.tasks_confirmed, first.tasks_waiting) == (1, 0, 1)
        assert [(t.title, t.done_at is not None) for t in first.tasks] == [
            ("Получил форму", True),
            ("Прошёл по залу", False),
        ]
        assert (first.attempt_count, first.test_passed, first.passed_at) == (0, False, None)
        assert first.started_at is not None
        assert (second.due, second.started_at, second.steps_done) == (True, None, 0)
        assert second.current_step == "Куда вы пришли"


async def test_erased_staff_progress_is_deleted(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        erased, other = await newcomer("hall"), await newcomer("hall")
        for learner in (erased, other):
            await open_welcome(learner)
            await pass_steps(learner, ["hotel", "hall"])
            await start_welcome_test(learner, pass_percent=80)
            await mark_welcome_task(learner, "uniform", done=True)
        assert await delete_erased_staff_learning([erased.user_id]) == 5
        gone, kept = await welcome_overview([erased, other])
        assert (gone.started_at, gone.steps_done, gone.tasks_done) == (None, 0, 0)
        assert (kept.steps_done, kept.tasks_done) == (2, 1)


async def test_reading_for_home_marks_nothing(two_tenants: Tenants) -> None:
    """«Главная» и вход читают курс, не открывая его: «начат» ставит только сам раздел."""
    with tenant_context(two_tenants[0]):
        learner = await newcomer("hall")
        assert await read_welcome(learner) is None  # курса нет — не ошибка
        await upload()
        course = await read_welcome(learner)
        assert course is not None and course.started_at is None
        assert (await open_welcome(learner)).started_at is not None


async def test_own_people_place_and_the_one_to_go_to(two_tenants: Tenants) -> None:
    """«С чем вы пришли» ведёт к одному: к своему, иначе к общему, иначе к первому (§3)."""
    extra = """### С чем вы пришли. С чем?
- График | Шеф, Управляющий | До смены
- Замена | Шеф, Старший смены |
### Места. Рестораны
- Терраса | Второй |
- Веранда | Первый |
### Тест. Сколько ждут"""
    text = (
        COURSE.replace("| График | anna.png", "| График | anna.png | Зал")
        .replace("- Старший смены |", "- Шеф | Вера Выдуманная | Меню | | Кухня\n- Старший смены |")
        .replace("### Тест. Сколько ждут", extra)
        .replace("Дорожка: Кухня | Кухня", "Дорожка: Кухня | Кухня\nМесто: Веранда")
    )
    with tenant_context(two_tenants[0]):
        await upload(text)
        learner = await newcomer("hall")
        assert (await open_welcome(learner)).ask_track  # место по службе не узнать
        await choose_welcome_tracks(learner, ["Зал", "Веранда"])
        people, _, routes, places = (await read_welcome_step(learner, "hall")).cards
        assert [(p.position, p.mine) for p in people.people] == [
            ("Управляющий", True),
            ("Шеф", False),
            ("Старший смены", False),
        ]
        assert [(r.person.full_name, r.note) for r in routes.routes] == [
            ("Анна Примерова", "До смены"),  # свой человек, хотя назван вторым
            ("Борис Образцов", ""),  # своего нет — общий, а не чужой шеф
        ]
        assert routes.routes[0].person.photo_file_id == people.people[0].photo_file_id
        assert [(p.name, p.mine) for p in places.places] == [("Терраса", False), ("Веранда", True)]
