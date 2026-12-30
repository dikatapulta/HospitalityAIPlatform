"""Первая неделя и казахский текст Welcome-тренинга (spec 0118 §7–8)."""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from hospitality.modules.mentor.api import (
    ERR_MENTOR_TRANSLATION_UNAVAILABLE,
    ERR_MENTOR_WELCOME_UNAVAILABLE,
    START_UNIT,
    WEEK_UNIT,
    LearnerLanguage,
    WelcomeLearner,
    answer_welcome_question,
    confirm_welcome_task,
    mark_welcome_task,
    mark_welcome_translation,
    open_welcome,
    read_welcome_step,
    set_learner_language,
    start_welcome_test,
    unmark_translation,
    welcome_overview,
    welcome_translations,
)
from hospitality.modules.mentor.tests.conftest import make_user
from hospitality.modules.mentor.tests.welcome_data import (
    COURSE,
    KAZAKH_START,
    newcomer,
    pass_steps,
    upload,
)
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Tenants = tuple[uuid.UUID, uuid.UUID]

pytestmark = pytest.mark.usefixtures("fake_file_storage")


async def _marks(learner: WelcomeLearner) -> list[tuple[bool, bool]]:
    tasks = (await open_welcome(learner)).tasks
    return [(task.done_at is not None, task.confirmed_at is not None) for task in tasks]


async def test_newcomer_marks_and_another_person_confirms(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        learner, senior = await newcomer("hall"), await make_user("Старший")

        async def refused(call: object, status: int = 409) -> None:
            with pytest.raises(AppError) as raised:
                await call  # type: ignore[misc]
            assert (raised.value.code, raised.value.status_code) == (
                ERR_MENTOR_WELCOME_UNAVAILABLE,
                status,
            )

        def confirm(by: uuid.UUID, *, confirmed: bool = True, key: str = "uniform") -> object:
            return confirm_welcome_task(learner, key, confirmed=confirmed, actor_user_id=by)

        await refused(confirm(senior))  # новичок ещё не отметил
        for _ in range(2):
            await mark_welcome_task(learner, "uniform", done=True)
        assert await _marks(learner) == [(True, False), (False, False)]
        await mark_welcome_task(learner, "uniform", done=False)
        assert await _marks(learner) == [(False, False), (False, False)]
        await mark_welcome_task(learner, "uniform", done=True)
        await refused(confirm(learner.user_id))  # себе не подтверждают
        await confirm_welcome_task(learner, "uniform", confirmed=True, actor_user_id=senior)
        other = await make_user("Менеджер")
        await confirm_welcome_task(learner, "uniform", confirmed=True, actor_user_id=other)
        task = (await open_welcome(learner)).tasks[0]
        assert task.confirmed_by_user_id == senior  # повтор первое подтверждение не меняет
        await refused(mark_welcome_task(learner, "uniform", done=False))
        [summary] = await welcome_overview([learner])
        assert (summary.tasks_done, summary.tasks_confirmed) == (1, 1)
        await confirm_welcome_task(learner, "uniform", confirmed=False, actor_user_id=other)
        await mark_welcome_task(learner, "uniform", done=False)
        assert await _marks(learner) == [(False, False), (False, False)]
        await refused(mark_welcome_task(learner, "no-such", done=True), 404)
        await refused(mark_welcome_task(await newcomer("kitchen"), "hall-tour", done=True), 404)


async def _check(unit: str, digest: str) -> None:
    await mark_welcome_translation(
        unit,
        digest=digest,
        checked_on=date(2026, 12, 28),
        checker_title="портье",
        marked_by_user_id=await make_user("Менеджер"),
    )


async def test_kazakh_is_shown_only_after_the_check_and_dies_with_the_text(
    two_tenants: Tenants,
) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        learner = await newcomer("hall")
        await set_learner_language(learner.user_id, LearnerLanguage.KK)
        step = await read_welcome_step(learner, "hotel")
        assert (step.language, step.in_russian_note) == (LearnerLanguage.RU, True)
        units = {unit.unit: unit for unit in await welcome_translations()}
        assert [(u.unit, u.digest is not None) for u in units.values()] == [
            (START_UNIT, False),
            ("hotel", True),
            ("hall", False),
            ("kitchen", False),
            (WEEK_UNIT, True),
        ]
        for unit in ("hotel", WEEK_UNIT):
            await _check(unit, units[unit].digest or "")
        step = await read_welcome_step(learner, "hotel")
        assert (step.language, step.in_russian_note) == (LearnerLanguage.KK, False)
        assert step.state.title == "Сіз қайда келдіңіз"
        assert step.cards[0].title == "Қонақүй бір минутта"
        assert step.cards[0].photo_file_id is not None
        assert not (await read_welcome_step(await newcomer("hall"), "hotel")).in_russian_note
        course = await open_welcome(learner)
        assert [task.title for task in course.tasks] == ["Форма алдым", "Залды аралап шықтым"]
        assert [state.title for state in course.steps] == ["Сіз қайда келдіңіз", "Зал"]

        # Вопрос и разбор — тоже по-казахски; шаг без перевода — по-русски.
        await pass_steps(learner, ["hotel", "hall"])
        test = await start_welcome_test(learner, pass_percent=80)
        assert test.question is not None and test.question.text == "Қашан келу керек?"
        reply = await answer_welcome_question(learner, test.attempt_id, turn=0, choice=1)
        assert reply.explanation == "киім ауыстыру керек."
        assert reply.test.question is not None
        assert reply.test.question.text == "Сколько ждут меню?"

        # Правка русского текста снимает отметку только своего шага.
        await upload(COURSE.replace("Короткий текст.", "Новый текст."))
        assert (await read_welcome_step(learner, "hotel")).language is LearnerLanguage.RU
        assert (await open_welcome(learner)).tasks[0].title == "Форма алдым"
        assert await unmark_translation(units[WEEK_UNIT].digest or "")
        assert (await open_welcome(learner)).tasks[0].title == "Получил форму"


async def test_translation_sheet_pairs_every_line_the_newcomer_reads(two_tenants: Tenants) -> None:
    """Лист носителю (§8): строка к строке, верный ответ и запрет названы, числа сверены."""
    text = COURSE.replace("- тармақ", "- тармақ 5")
    text = text.replace(
        "### Карточка. Вторая\nЕщё текст.\n#### Қазақша. Екінші\nТағы мәтін.",
        "### Можно или нельзя. Вид\n- Лак | Скалывается.\n+ Часы | Можно.\n"
        "#### Қазақша. Сырт келбет\n- Лак | Түседі.\n+ Сағат | Болады.",
    )
    with tenant_context(two_tenants[0]):
        await upload(text)
        start, hotel, hall, _, week = await welcome_translations()
    assert start.digest is None and [line.kk for line in start.lines] == [None, None, None]
    assert [(line.role.value, line.ru, line.kk) for line in hotel.lines] == [
        ("step", "Куда вы пришли", "Сіз қайда келдіңіз"),
        ("card", "Отель за минуту", "Қонақүй бір минутта"),
        ("text", "Короткий текст.", "Қысқа мәтін."),
        ("text", "пункт", "тармақ 5"),
        ("remember", "улыбка бесплатна", "күлкі тегін"),
        ("card", "Вид", "Сырт келбет"),
        ("denied", "Лак", "Лак"),
        ("why", "Скалывается.", "Түседі."),
        ("allowed", "Часы", "Сағат"),
        ("why", "Можно.", "Болады."),
        ("question", "Когда приходить?", "Қашан келу керек?"),
        ("right", "За 15 минут", "15 минут бұрын"),
        ("wrong", "Ровно к началу", "Дәл басталғанда"),
        ("why", "нужно переодеться.", "киім ауыстыру керек."),
    ]
    assert hotel.numbers_differ  # в переводе — лишнее «5»
    # Перевода нет — строки видны, казахская сторона пуста, числа сверять не с чем.
    assert hall.digest is None and not hall.numbers_differ
    assert ("text", "Управляющий · График", None) in [(x.role, x.ru, x.kk) for x in hall.lines]
    assert [(line.role, line.kk) for line in week.lines] == [
        ("task", "Форма алдым"),
        ("task", "Залды аралап шықтым"),
    ]


async def test_check_of_a_changed_or_partial_text_is_refused(two_tenants: Tenants) -> None:
    with tenant_context(two_tenants[0]):
        await upload()
        old = next(u for u in await welcome_translations() if u.unit == "hotel")
        await upload(COURSE.replace("Қысқа мәтін.", "Басқа мәтін."))
        for unit, digest in (("hotel", old.digest or ""), ("hall", ""), ("no-such", "x")):
            with pytest.raises(AppError) as raised:
                await _check(unit, digest)
            assert raised.value.code == ERR_MENTOR_TRANSLATION_UNAVAILABLE
        assert all(unit.check is None for unit in await welcome_translations())


async def test_start_of_the_course_is_one_sheet_and_kazakh_after_the_check(
    two_tenants: Tenants,
) -> None:
    with tenant_context(two_tenants[0]):
        await upload(KAZAKH_START)
        learner = await newcomer()
        await set_learner_language(learner.user_id, LearnerLanguage.KK)
        start = (await welcome_translations())[0]
        assert start.unit == START_UNIT and start.digest is not None
        assert [(line.role.value, line.ru, line.kk) for line in start.lines] == [
            ("course", "Добро пожаловать в «Пример»", "«Пример»-ге қош келдіңіз"),
            ("greeting", "Коротко о главном.", "Ең бастысы қысқаша."),
            ("track", "Зал", "Зал kk"),
            ("track", "Кухня", "Ас үй"),
        ]
        # Без отметки — по-русски, как раньше.
        course = await open_welcome(learner)
        assert (course.title, course.greeting) == (
            "Добро пожаловать в «Пример»",
            "Коротко о главном.",
        )
        assert [option.label for option in course.track_options] == ["Зал", "Кухня"]
        await _check(START_UNIT, start.digest)
        course = await open_welcome(learner)
        assert (course.title, course.greeting) == (
            "«Пример»-ге қош келдіңіз",
            "Ең бастысы қысқаша.",
        )
        # Выбор — по-русски, как в курсе и в «Для:»: показ его не меняет.
        assert [(o.name, o.label) for o in course.track_options] == [
            ("Зал", "Зал kk"),
            ("Кухня", "Ас үй"),
        ]
        await set_learner_language(learner.user_id, LearnerLanguage.RU)
        assert (await open_welcome(learner)).title == "Добро пожаловать в «Пример»"
        # Правка названия снимает отметку начала, шаги не трогает.
        await upload(KAZAKH_START.replace("Қазақша: Ас үй", "Қазақша: Асхана"))
        await set_learner_language(learner.user_id, LearnerLanguage.KK)
        assert (await open_welcome(learner)).title == "Добро пожаловать в «Пример»"
