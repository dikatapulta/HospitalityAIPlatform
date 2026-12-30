"""Разметка курса Welcome-тренинга (spec 0118 §3–4, §6, §8): без базы и архива."""

from __future__ import annotations

import pytest

from hospitality.modules.mentor.tests.welcome_data import COURSE, DEMO, DEMO_PHOTOS, SERVICES
from hospitality.modules.mentor.welcome_cards import WelcomeMarkupError
from hospitality.modules.mentor.welcome_course import (
    START_UNIT,
    WEEK_UNIT,
    BlockKind,
    CardKind,
    WelcomeCourse,
    questions_digest,
    questions_of,
    resolve_tracks,
)
from hospitality.modules.mentor.welcome_markup import ParsedWelcome, parse_welcome


def _parse(text: str = COURSE) -> ParsedWelcome:
    return parse_welcome([("course.md", text)], service_names=SERVICES)


def _course(old: str = "", new: str = "") -> WelcomeCourse:
    assert old in COURSE
    return _parse(COURSE.replace(old, new, 1) if old else COURSE).course


def test_demo_course_of_the_repository_is_valid() -> None:
    parsed = parse_welcome([("demo_welcome.md", DEMO)], service_names={"fnb": "F&B"})
    course = parsed.course
    assert [step.key for step in course.steps if step.translated] == ["hotel"]
    # Пример показывает каждый вид карточки и строки: он же образец менеджеру.
    cards = [card for step in course.steps for card in step.cards]
    assert {card.kind for card in cards} == set(CardKind)
    blocks = [block for card in cards for block in card.ru.blocks]
    blocks += [block for card in cards for item in card.ru.faq for block in item.steps]
    assert {block.kind for block in blocks} == set(BlockKind)
    # Службы у дорожек не названы: кем и где работает, человек ответит сам (§4).
    assert resolve_tracks(course, chosen=None, service_keys=["fnb"]).ask
    pictures = {path.name for path in DEMO_PHOTOS.iterdir()}
    assert {ref.name for ref in parsed.photos} == pictures


def test_course_tree() -> None:
    parsed = _parse()
    course = parsed.course
    assert course.title == "Добро пожаловать в «Пример»"
    assert [(t.name, t.service_keys) for t in course.tracks] == [
        ("Зал", ("hall",)),
        ("Кухня", ("kitchen",)),
    ]
    hotel, hall, kitchen = course.steps
    first = hotel.cards[0]
    assert (first.kind, first.photo) == (CardKind.TEXT, "lobby.png")
    assert [(block.kind, block.text) for block in first.ru.blocks] == [
        (BlockKind.PARAGRAPH, "Короткий текст."),
        (BlockKind.ITEM, "пункт"),
        (BlockKind.REMEMBER, "улыбка бесплатна"),
    ]
    assert first.kk is not None and first.kk.blocks[2].text == "күлкі тегін"
    people, places = hall.cards
    assert [(p.position, p.topics) for p in people.ru.people] == [
        ("Управляющий", "График"),
        ("Старший смены", "Замены"),
    ]
    assert places.place_photos == ("canteen.png", None)
    assert places.ru.places[1].hours == ""
    assert kitchen.cards[0].ru.faq[0].answer == "Сменную обувь."
    assert [q.correct for _, q in questions_of(course.steps)] == [0, 1, 0]
    assert [task.tracks for task in course.tasks] == [(), ("Зал",)]
    # Имена людей в курс не попадают — только в строки людей (§9).
    assert "Примерова" not in course.model_dump_json()
    assert [(s.step_key, s.full_name, s.photo) for s in parsed.people] == [
        ("hall", "Анна Примерова", "anna.png"),
        ("hall", "Борис Образцов", None),
    ]
    assert WelcomeCourse.model_validate(course.model_dump(mode="json")) == course


def test_files_are_one_text_and_a_restaurant_brings_its_own_track() -> None:
    """Шаг ресторана — ещё один файл: дорожка объявлена в нём, а общий файл о ней знает."""
    restaurant = """Дорожка: Веранда
## Шаг. Веранда: меню
Ключ: veranda
Для: веранда
### Карточка. Хиты
- суп
"""
    common = COURSE.replace("Для: Зал\n### Люди", "Для: Зал, Веранда\n### Люди", 1)
    course = parse_welcome(
        [("20_veranda.md", restaurant), ("10_common.md", common)], service_names=SERVICES
    ).course
    assert [step.key for step in course.steps] == ["hotel", "hall", "kitchen", "veranda"]
    assert course.steps[1].tracks == ("Зал", "Веранда")
    assert course.steps[3].tracks == ("Веранда",)  # как объявлена, а не как написана в «Для:»


@pytest.mark.parametrize(
    ("old", "new", "line", "problem"),
    [
        ("Название: Добро", "Заголовок: Добро", 1, "до первого «##» ждём"),
        ("| Ресторан", "| Рестаран", 2, "службы «Рестаран» в отеле нет; есть: Ресторан, Кухня"),
        ("Дорожка: Кухня", "Дорожка: зал", 3, "дорожка «зал» уже объявлена"),
        ("## Шаг. Куда", "## Глава. Куда", 4, "заголовок «##» — «Шаг. Название»"),
        ("## Шаг. Куда", "# Шаг. Куда", 4, "заголовки курса — «##»"),
        ("Ключ: hotel", "Для: Зал", 4, "нет строки «Ключ: …»"),
        ("Ключ: hotel", "Ключ: Отель", 5, "ключ — латинские буквы"),
        ("Ключ: hotel", f"Ключ: {WEEK_UNIT}", 5, "уже занят"),
        ("Ключ: hall\n", "Ключ: hotel\n", 29, "ключ «hotel» уже занят"),
        ("Для: Зал\n### Люди", "Для: Бар\n### Люди", 30, "дорожки «Бар» нет"),
        ("### Карточка. Отель", "### Слайд. Отель", 7, "в шаге бывают «### Карточка.»"),
        ("Фото: lobby.png", "Фото: https://example.com/a.png", 8, "а не адрес"),
        ("Фото: lobby.png", "Фото: ../a.png", 8, "а не адрес"),
        ("Фото: lobby.png", "Фото: lobby.heic", 8, "JPG, PNG или WebP"),
        ("Короткий текст.", "Фото: b.png", 9, "второе «Фото:»"),
        ("Короткий текст.", "x" * 1501, 7, "длиннее 1500 знаков"),
        ("Короткий текст.", "текст\x00", 9, "служебный знак"),
        ("- тармақ\n", "", 12, "не те же строки"),
        ("Ещё текст.\n#### Қазақша. Екінші\nТағы мәтін.\n", "", 16, "нет текста"),
        ("+ За 15 минут", "- За 15 минут", 20, "верный вариант («+») у вопроса ровно один"),
        ("- Ровно к началу\n", "", 20, "от 2 до 6"),
        ("Почему: нужно переодеться.\n", "", 20, "нет строки «Почему: …»"),
        ("+ 15 минут бұрын", "- 15 минут бұрын", 24, "верный вариант"),
        ("+ 15 минут бұрын\n- Дәл", "- 15 минут бұрын\n+ Дәл", 24, "в том же порядке"),
        ("- Старший смены |", "- Управляющий |", 33, "должность «Управляющий» в этом шаге"),
        ("| Борис Образцов | Замены |", "| Борис Образцов |", 33, "с чем обращаться"),
        ("Борис Образцов | Замены |", " | Замены | b.png", 33, "фото без имени"),
        ("О: Сменную обувь.\n", "", 44, "нет ответа «О: …»"),
        ("### Дело. Получил", "### Карточка. Получил", 52, "только дела"),
        ("Дорожка: Зал | Ресторан", "Дорожка: Зал | | a.png | b", 2, "лишняя ячейка «b»"),
        ("Дорожка: Зал | Ресторан", "Дорожка: Зал | | a.png | | ещё", 2, "лишняя ячейка «ещё»"),
        ("Дорожка: Кухня | Кухня", "Место: Веранда | | | x", 3, "«Место: Название | службы"),
        ("Название: Добро", "Қазақша: Курс\nНазвание: Добро", 1, "сразу под «Название:»"),
        ("Дорожка: Кухня | Кухня", "Қазақша: Ас үй\nҚазақша: Ас үй", 4, "сразу под"),
        ("Дорожка: Кухня | Кухня", "Дорожка: Кухня | Кухня\nҚазақша:", 4, "после двоеточия пусто"),
        ("Ключ: hotel", f"Ключ: {START_UNIT}", 5, "уже занят"),
        ("Дорожка: Зал | Ресторан", "Дорожка: Зал | | hall.heic", 2, "JPG, PNG или WebP"),
        ("- пункт\n", "- | пункт\n", 10, "обе части не пусты"),
        ("- пункт\n", "- 1 | 2 | 3\n", 10, "одна «|»"),
        ("- пункт\n", f"- {'ж' * 61} | пункт\n", 10, "до 60 знаков"),
        ("- пункт\n", "Телефон: сто двенадцать | Служба\n", 10, "Телефон: 112 |"),
        ("| anna.png", "| anna.png | Бар", 32, "дорожки «Бар» нет"),
        ("О: Сменную обувь.", "- сразу пункт", 46, "ждём строку «О: …»"),
        ("Ключ: hotel", "Ключ: hotel\nДень: 1", 4, "только у дела"),
        ("Ключ: uniform", "Ключ: uniform\nДень: 8", 54, "от 1 до 7"),
    ],
)
def test_markup_error_names_file_and_line(old: str, new: str, line: int, problem: str) -> None:
    assert old in COURSE
    with pytest.raises(WelcomeMarkupError) as raised:
        _parse(COURSE.replace(old, new, 1))
    assert (raised.value.file_name, raised.value.line) == ("course.md", line)
    assert problem in str(raised.value)


def test_hotel_without_services_is_told_to_drop_the_name() -> None:
    with pytest.raises(WelcomeMarkupError) as raised:
        parse_welcome([("course.md", COURSE)], service_names={})
    assert "служб в отеле нет — уберите «Ресторан» после «|»" in str(raised.value)


def test_kazakh_of_the_start_stands_under_its_line() -> None:
    """«Қазақша:» под «Название:», «Приветствие:», «Дорожка:» и «Место:» — их перевод (§8)."""
    text = COURSE.replace(
        "Дорожка: Зал | Ресторан\n",
        "Қазақша: Қош келдіңіз\nПриветствие: Привет\nҚазақша: Сәлем\n"
        "Дорожка: Зал | Ресторан\nҚазақша: Зал kk\nМесто: Веранда\nҚазақша: Веранда kk\n",
    )
    course = _parse(text).course
    assert (course.title_kk, course.greeting_kk) == ("Қош келдіңіз", "Сәлем")
    assert [(t.name, t.name_kk) for t in course.tracks] == [
        ("Зал", "Зал kk"),
        ("Веранда", "Веранда kk"),
        ("Кухня", None),
    ]
    # Дорожка без перевода — листа «Начало» к проверке нет; переведено всё — есть.
    assert START_UNIT not in course.pair_digests
    whole = _parse(
        text.replace("Дорожка: Кухня | Кухня\n", "Дорожка: Кухня | Кухня\nҚазақша: Ас үй\n")
    )
    assert START_UNIT in whole.course.pair_digests
    assert START_UNIT not in _parse(text.replace("Қазақша: Сәлем\n", "")).course.pair_digests
    # Шаги свои отметки держат по-прежнему: начало в их отпечаток не входит.
    assert whole.course.steps[0].pair_digest == _course().steps[0].pair_digest


def test_course_needs_a_file_a_title_and_a_step() -> None:
    for files, problem in (
        ([], "нет файла курса .md"),
        ([("a.md", "Дорожка: Зал\n")], "нет строки «Название: …»"),
        ([("a.md", "Название: Курс\n")], "нет ни одного шага"),
        # Иначе у горничной курс пуст — и «пройден», едва открыт.
        (
            [("a.md", COURSE.replace("Ключ: hotel", "Ключ: hotel\nДля: Зал"))],
            "нет ни одного общего шага",
        ),
    ):
        with pytest.raises(WelcomeMarkupError, match=problem):
            parse_welcome(files, service_names=SERVICES)


def test_word_spaces_and_emoji_are_plain_text() -> None:
    course = _course("Короткий текст.", "Короткий\u00a0текст 👩‍🍳.")
    assert course.steps[0].cards[0].ru.blocks[0].text == "Короткий\u00a0текст 👩‍🍳."


def test_step_digest_is_the_russian_text_only() -> None:
    """Пометка «обновился» — о прочитанном тексте (§6): фото, перевод, люди и тест не в счёт."""
    before = _course().steps
    assert _course("Короткий текст.", "Новый текст.").steps[0].digest != before[0].digest
    for old, new in (
        ("Фото: lobby.png\n", ""),
        ("Қысқа мәтін.", "Басқа мәтін."),
        ("+ За 15 минут", "+ За 20 минут"),
    ):
        assert _course(old, new).steps[0].digest == before[0].digest
    assert _course("Анна Примерова", "Вера Новая").steps[1].digest == before[1].digest
    assert _course("| График |", "| Отпуск |").steps[1].digest != before[1].digest


def test_pair_digest_exists_only_for_a_whole_translation() -> None:
    course = _course()
    assert set(course.pair_digests) == {"hotel", WEEK_UNIT}
    for old, new in (
        ("Қысқа мәтін.", "Басқа мәтін."),
        ("Короткий текст.", "Новый текст."),
        ("Дәл басталғанда", "Кейінірек"),
    ):
        assert _course(old, new).pair_digests["hotel"] != course.pair_digests["hotel"]
    partial = _course("#### Қазақша. Екінші\nТағы мәтін.\n", "")
    assert "hotel" not in partial.pair_digests
    assert WEEK_UNIT not in _course("Қазақша: Форма алдым\n", "").pair_digests


def test_questions_digest_changes_with_questions_only() -> None:
    before = questions_digest(_course().steps)
    assert questions_digest(_course("Короткий текст.", "Новый.").steps) == before
    assert questions_digest(_course("+ За 15 минут", "+ За 20 минут").steps) != before


@pytest.mark.parametrize(
    ("chosen", "services", "tracks", "ask"),
    [
        (None, ["hall"], ("Зал",), False),
        (None, ["hall", "kitchen"], ("Зал", "Кухня"), False),
        (None, ["housekeeping"], (), False),  # у всех дорожек службы названы — она не на них
        (["Кухня"], ["hall"], ("Кухня",), False),  # выбор человека сильнее службы
        ([], ["hall"], (), False),  # «ни одной» — тоже выбор
        (["Бар"], ["hall"], ("Зал",), False),  # выбранной дорожки в курсе больше нет
    ],
)
def test_tracks_of_a_person(
    chosen: list[str] | None, services: list[str], tracks: tuple[str, ...], ask: bool
) -> None:
    choice = resolve_tracks(_course(), chosen=chosen, service_keys=services)
    assert (choice.tracks, choice.ask) == (tracks, ask)


def test_track_is_asked_when_the_service_does_not_decide() -> None:
    shared = _course("Дорожка: Кухня | Кухня", "Дорожка: Кухня | Ресторан")
    assert resolve_tracks(shared, chosen=None, service_keys=["hall"]).ask
    unnamed = _course("Дорожка: Кухня | Кухня", "Дорожка: Кухня")
    assert resolve_tracks(unnamed, chosen=None, service_keys=["housekeeping"]).ask
    assert not resolve_tracks(unnamed, chosen=None, service_keys=["hall"]).ask


SHIFT = """Название: Курс
Приветствие: За полчаса — о главном.
Фото: lobby.png
Дорожка: Зал | Ресторан | anna.png
Дорожка: Кухня | Кухня
Место: Веранда
## Шаг. Смена
Ключ: shift
### Карточка. Утро
- 08:45 | Переодеться
! Не входить без обуви
Телефон: 112 | Служба спасения
#### Қазақша. Таң
- 08:45 | Киім ауыстыру
! Аяқ киімсіз кірмеңіз
Телефон: 112 | Құтқару қызметі
### С чем вы пришли. Вопрос?
- График | Управляющий, Шеф | До смены
- Справка | Кадры |
#### Қазақша. Сұрақ?
- Кесте | Ауысымға дейін
- Анықтама
### Люди. Команда
- Управляющий | Анна | График | | Зал
- Шеф | | График | | кухня, Веранда
- Кадры | | Справки
### Вопрос — ответ. Опасность
В: Дым
О: Выходите.
- Звоните 101
! Не лифтом
В: Порез
О: Скажите шефу.
### Можно или нельзя. Вид
+ Часы | Не мешают.
- Лак | Скалывается.
## Первая неделя
### Дело. Форма
Ключ: uniform
День: 1
### Дело. Обход
Ключ: tour
"""


def test_new_kinds_of_cards_and_lines() -> None:
    course = _parse(SHIFT).course
    assert (course.greeting, course.photo) == ("За полчаса — о главном.", "lobby.png")
    assert [(t.name, t.place, t.photo) for t in course.tracks] == [
        ("Зал", False, "anna.png"),
        ("Кухня", False, None),
        ("Веранда", True, None),
    ]
    assert course.image_names == ("lobby.png", "anna.png")
    text, routes, people, faq, choices = course.steps[0].cards
    assert [(b.kind, b.label, b.text) for b in text.ru.blocks] == [
        (BlockKind.ITEM, "08:45", "Переодеться"),
        (BlockKind.BAN, "", "Не входить без обуви"),
        (BlockKind.PHONE, "112", "Служба спасения"),
    ]
    assert text.kk is not None and text.kk.shape == text.ru.shape
    assert [(r.question, r.positions, r.note) for r in routes.ru.routes] == [
        ("График", ("Управляющий", "Шеф"), "До смены"),
        ("Справка", ("Кадры",), ""),
    ]
    # Должность — ключ места, в переводе её не пишут: она та же.
    assert routes.kk is not None
    assert [r.positions for r in routes.kk.routes] == [("Управляющий", "Шеф"), ("Кадры",)]
    assert people.people_tracks == (("Зал",), ("Кухня", "Веранда"), ())
    assert [[b.kind for b in item.steps] for item in faq.ru.faq] == [
        [BlockKind.ITEM, BlockKind.BAN],
        [],
    ]
    assert [(c.text, c.allowed, c.why) for c in choices.ru.choices] == [
        ("Часы", True, "Не мешают."),
        ("Лак", False, "Скалывается."),
    ]
    assert [task.day for task in course.tasks] == [1, None]
    assert WelcomeCourse.model_validate(course.model_dump(mode="json")) == course


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ("Управляющий, Шеф | До", "Директор | До", "должности «Директор» в карточках «Люди»"),
        ("- Справка | Кадры |", "- Справка | |", "не сказано, к кому идти"),
        ("+ Часы | Не мешают.", "+ Часы", "нет объяснения"),
        ("+ Часы", "Часы", "здесь ждём строки"),
        ("Телефон: 112 | Құтқару", "Телефон: 113 | Құтқару", "не те же строки"),
        ("- Кесте | Ауысымға дейін", "- Кесте", "не те же строки"),
        ("- Анықтама\n", "- Анықтама\n- Тағы\n", "не столько же"),
        ("- 08:45 | Киім", "- Киім", "не те же строки"),
    ],
)
def test_errors_of_new_kinds(old: str, new: str, problem: str) -> None:
    assert old in SHIFT
    with pytest.raises(WelcomeMarkupError, match=problem):
        _parse(SHIFT.replace(old, new, 1))


def test_kazakh_places_keep_floor_and_hours() -> None:
    """Пустая казахская ячейка там, где русская заполнена, — столовая без этажа и часов."""
    russian = "- Раздевалка | Минус первый |\n"
    kazakh = "#### Қазақша. Қайда не бар\n- Асхана | Минус бірінші | 12:00–15:00\n- Киім | {} |\n"
    assert _course(russian, russian + kazakh.format("Минус бірінші")).steps[1].cards[1].kk
    with pytest.raises(WelcomeMarkupError, match="не те же строки"):
        _course(russian, russian + kazakh.format(""))


def test_place_is_asked_apart_from_the_job() -> None:
    course = _parse(SHIFT).course
    # Занятие известно по службе, место — нет: спросить, а занятие уже отметить.
    choice = resolve_tracks(course, chosen=None, service_keys=["hall"])
    assert (choice.tracks, choice.ask) == (("Зал",), True)
    # Кто не в зале и не на кухне, того о месте работы не спрашивают.
    choice = resolve_tracks(course, chosen=None, service_keys=["housekeeping"])
    assert (choice.tracks, choice.ask) == ((), False)
    assert not resolve_tracks(course, chosen=["Зал"], service_keys=["hall"]).ask
