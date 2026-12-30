"""Разметка курса Welcome-тренинга (spec 0118 §3, §8) → `WelcomeCourse`.

Контракт данных тенанта, как разметка кодекса (`codex.py`). Файлы `.md` архива читаются по
имени как один текст; пример целиком — `tools/demo_welcome.md`:

  Название: …              до первого заголовка файла; одно на курс
  Приветствие: …           там же, под названием на экране начала; необязательно
  Фото: lobby.jpg          там же, фото экрана начала; необязательно
  Дорожка: Зал | Ресторан | hall.jpg   кем работает; после «|» — службы отеля через запятую и
                           фото, оба необязательны
  Место: Ресторан «Пример» | Ресторан  где работает; строка та же, вопрос новичку — отдельный
  Қазақша: …               казахский текст строки выше — названия, приветствия, дорожки, места;
                           необязательно
  ## Шаг. …                шаг; строками под ним — Ключ: hotel (латиницей, обязательно),
                           Для: Зал, Кухня (дорожки и места; нет — всем), Қазақша: … (название
                           по-казахски)
  ### Карточка. …          абзацы, «- пункт», «- 08:45 | пункт с колонкой», «! чего не делать»,
                           «Запомни: …», «Телефон: 112 | чей», «Фото: lobby.jpg»
  ### Люди. …              «- Должность | Имя Фамилия | С чем обращаться | photo.jpg | Зал»;
                           последнее — чей это человек, нет — общий
  ### Места. …             «- Название | Этаж | Часы | photo.jpg»
  ### Вопрос — ответ. …    «В: …» и «О: …» парами; под «О:» — «- пункт» и «! чего не делать»
  ### С чем вы пришли. …   «- Вопрос | Должность из «Люди» этого шага | Что сделать»; должностей
                           через запятую несколько — человек увидит свою
  ### Можно или нельзя. …  «+ Часы | почему можно» и «- Яркий лак | почему нельзя»
  ### Тест. …              вопрос теста: «+ верный», «- неверный», «Почему: …»
  #### Қазақша. …          казахский текст карточки или вопроса выше: те же строки без имён,
                           должностей и фото; «Есте сақта:», «С:» и «Ж:», «Неге:»
  ## Первая неделя         список дел, каждое — «### Дело. …» с «Ключ:», «День: 1», «Для:»,
                           «Қазақша:»

Ошибка — `WelcomeMarkupError` с файлом и строкой. Содержимое карточек — `welcome_cards.py`.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from hospitality.modules.mentor.welcome_cards import (
    Line,
    PersonSeed,
    PhotoRef,
    RouteRef,
    WelcomeMarkupError,
    parse_card,
    parse_question,
    photo_ref,
)
from hospitality.modules.mentor.welcome_course import (
    START_UNIT,
    WEEK_UNIT,
    Card,
    CardKind,
    Question,
    Step,
    Track,
    WeekTask,
    WelcomeCourse,
)

MAX_STEPS: Final = 40
MAX_CARDS_IN_STEP: Final = 20
MAX_QUESTIONS: Final = 100
MAX_TASKS: Final = 60
MAX_TRACKS: Final = 20
MAX_TITLE_CHARS: Final = 150
MAX_GREETING_CHARS: Final = 400
WEEK_DAYS: Final = 7

_HEADING = re.compile(r"^(#+)\s*(.*)$")
_STEP = re.compile(r"^Шаг\.\s+(.+)$")
_WEEK = re.compile(r"^Первая неделя\.?$")
_TASK = re.compile(r"^Дело\.\s+(.+)$")
_BLOCK = re.compile(
    r"^(Карточка|Люди|Места|Вопрос\s*[-–—]\s*ответ|С чем вы пришли|Можно или нельзя|Тест)"
    r"\.\s+(.+)$"
)
_KAZAKH = re.compile(r"^Қазақша\.\s+(.+)$")
_ATTRIBUTE = re.compile(r"^(Ключ|Для|Қазақша|День):\s*(.*)$")
_HEADER = re.compile(r"^(Название|Приветствие|Фото|Дорожка|Место|Қазақша):\s*(.*)$")
_KEY = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_KINDS: Final = {
    "Карточка": CardKind.TEXT,
    "Люди": CardKind.PEOPLE,
    "Места": CardKind.PLACES,
    "С чем вы пришли": CardKind.ROUTES,
    "Можно или нельзя": CardKind.CHOICES,
}


@dataclass
class _Node:
    """Заголовок со своими строками и заголовками уровнем ниже."""

    line: Line  # строка заголовка; `text` — сам заголовок без «#»
    body: list[Line] = field(default_factory=list)
    children: list[_Node] = field(default_factory=list)


@dataclass(frozen=True)
class ParsedWelcome:
    course: WelcomeCourse
    people: tuple[PersonSeed, ...]  # кто стоит на местах карточек «Люди» по архиву
    photos: tuple[PhotoRef, ...]  # все упоминания фото — сверить с архивом


def parse_welcome(
    files: Sequence[tuple[str, str]], *, service_names: Mapping[str, str]
) -> ParsedWelcome:
    """Разобрать файлы `(имя, текст)`; `service_names` — службы отеля, ключ → название."""
    if not files:
        raise WelcomeMarkupError("—", 0, "в архиве нет файла курса .md")
    roots = [_read_nodes(name, text) for name, text in sorted(files)]
    parser = _Parser(service_names)
    # Дорожки — раньше шагов: файл ресторана вправе назвать дорожку, объявленную ниже.
    for root in roots:
        for line in root.body:
            parser.add_header(line)
    for root in roots:
        for node in root.children:
            parser.add_section(node)
    return parser.finish()


def _read_nodes(name: str, text: str) -> _Node:
    """Дерево заголовков файла: корень — строки до первого «##»."""
    root = _Node(Line(name, 1, ""))
    path = [root]  # корень, «##», «###», «####» — открытые заголовки
    normalized = unicodedata.normalize("NFC", text.removeprefix("\ufeff"))
    for number, raw in enumerate(normalized.replace("\r\n", "\n").split("\n"), 1):
        line = Line(name, number, raw.strip())
        if not line.text:
            continue
        # NUL не примет JSONB; неразрывный пробел и эмодзи из Word — обычный текст.
        if any(unicodedata.category(sign) == "Cc" and sign != "\t" for sign in line.text):
            line.fail("в строке есть служебный знак — перепечатайте её")
        heading = _HEADING.match(line.text)
        if heading is None:
            path[-1].body.append(line)
            continue
        level = len(heading.group(1)) - 1
        if not 1 <= level <= 3:
            line.fail("заголовки курса — «##», «###» и «####»")
        if level > len(path):
            line.fail(f"над этим заголовком нет заголовка «{'#' * level}»")
        node = _Node(Line(name, number, heading.group(2).strip()))
        path[level - 1].children.append(node)
        path[level:] = [node]
    return root


class _Parser:
    def __init__(self, service_names: Mapping[str, str]) -> None:
        self._services = {name.strip().casefold(): key for key, name in service_names.items()}
        self._service_names = tuple(service_names.values())
        self._title = ""
        self._title_kk: str | None = None
        self._greeting = ""
        self._greeting_kk: str | None = None
        # Строка начала, которую переводит «Қазақша:» ниже: (файл, что это, ключ дорожки).
        self._translatable: tuple[str, str, str] | None = None
        self._photo: str | None = None
        self._tracks: dict[str, Track] = {}  # по названию без учёта регистра
        self._steps: list[Step] = []
        self._tasks: list[WeekTask] = []
        self._people: list[PersonSeed] = []
        self._photos: list[PhotoRef] = []
        self._keys: set[str] = {START_UNIT, WEEK_UNIT}

    def add_section(self, node: _Node) -> None:
        if step := _STEP.match(node.line.text):
            self._add_step(node, _title(node.line, step.group(1)))
        elif _WEEK.match(node.line.text):
            self._add_week(node)
        else:
            node.line.fail("заголовок «##» — «Шаг. Название» или «Первая неделя»")

    def finish(self) -> ParsedWelcome:
        if not self._title:
            raise WelcomeMarkupError("—", 0, "в курсе нет строки «Название: …»")
        if not self._steps:
            raise WelcomeMarkupError("—", 0, "в курсе нет ни одного шага («## Шаг. Название»)")
        if all(step.tracks for step in self._steps):
            # Иначе у сотрудника вне дорожек курс пуст и «пройден», едва открыт (§5).
            raise WelcomeMarkupError("—", 0, "нет ни одного общего шага — без строки «Для:»")
        course = WelcomeCourse(
            title=self._title,
            title_kk=self._title_kk,
            greeting=self._greeting,
            greeting_kk=self._greeting_kk,
            photo=self._photo,
            tracks=tuple(self._tracks.values()),
            steps=tuple(self._steps),
            tasks=tuple(self._tasks),
        )
        return ParsedWelcome(course, tuple(self._people), tuple(self._photos))

    def add_header(self, line: Line) -> None:
        header = _HEADER.match(line.text)
        if header is None:
            line.fail(
                "до первого «##» ждём строки «Название: …», «Приветствие: …», «Фото: …», "
                "«Дорожка: …», «Место: …» и «Қазақша: …»"
            )
        name, value = header.group(1), header.group(2).strip()
        if name == "Қазақша":
            self._add_kazakh(line, value)
            return
        self._translatable = (line.file, name, value.split("|")[0].strip().casefold())
        if name in ("Дорожка", "Место"):
            self._add_track(line, value, place=name == "Место")
        elif name == "Название":
            if self._title:
                line.fail("у курса второе «Название:»")
            self._title = _title(line, value)
        elif name == "Приветствие":
            if self._greeting:
                line.fail("у курса второе «Приветствие:»")
            self._greeting = _title(line, value, MAX_GREETING_CHARS)
        else:
            self._translatable = None
            if self._photo is not None:
                line.fail("у начала курса второе «Фото:»")
            self._photo = self._take_photo(line, value)

    def _add_kazakh(self, line: Line, value: str) -> None:
        """«Қазақша:» под «Название:», «Приветствие:», «Дорожка:» или «Место:» — их перевод."""
        target, self._translatable = self._translatable, None
        if target is None or target[0] != line.file:
            line.fail(
                "строка «Қазақша:» — сразу под «Название:», «Приветствие:», «Дорожка:» "
                "или «Место:», которые она переводит"
            )
        _, name, track = target
        if name == "Название":
            self._title_kk = _title(line, value)
        elif name == "Приветствие":
            self._greeting_kk = _title(line, value, MAX_GREETING_CHARS)
        else:
            translated = _title(line, value)
            self._tracks[track] = self._tracks[track].model_copy(update={"name_kk": translated})

    def _add_track(self, line: Line, value: str, *, place: bool) -> None:
        cells = [cell.strip() for cell in value.split("|")]
        name, services, photo = [*cells, "", ""][:3]
        name = _title(line, name)
        if extra := next((cell for cell in cells[3:] if cell), None):
            label = "Место" if place else "Дорожка"
            line.fail(f"лишняя ячейка «{extra}»: строка — «{label}: Название | службы | фото.jpg»")
        if name.casefold() in self._tracks:
            line.fail(f"дорожка «{name}» уже объявлена")
        if "," in name:
            line.fail("в названии дорожки не бывает запятой: ею разделяют дорожки в «Для:»")
        _limit(line, len(self._tracks), MAX_TRACKS, "дорожек")
        self._tracks[name.casefold()] = Track(
            name=name,
            service_keys=tuple(self._service_key(line, service) for service in _names(services)),
            place=place,
            photo=self._take_photo(line, photo) if photo else None,
        )

    def _take_photo(self, line: Line, value: str) -> str:
        ref = photo_ref(line, value)
        self._photos.append(ref)
        return ref.name

    def _service_key(self, line: Line, name: str) -> str:
        key = self._services.get(name.casefold())
        if key is None and not self._service_names:
            line.fail(f"служб в отеле нет — уберите «{name}» после «|»")
        if key is None:
            line.fail(f"службы «{name}» в отеле нет; есть: {', '.join(self._service_names)}")
        return key

    def _add_step(self, node: _Node, title: str) -> None:
        _limit(node.line, len(self._steps), MAX_STEPS, "шагов")
        key, tracks, title_kk, day = self._attributes(node)
        if day is not None:
            node.line.fail("строка «День:» бывает только у дела первой недели")
        cards: list[Card] = []
        questions: list[Question] = []
        positions: dict[str, str] = {}
        routes: list[RouteRef] = []
        for child in node.children:
            block = _BLOCK.match(child.line.text)
            if block is None:
                child.line.fail(
                    "в шаге бывают «### Карточка.», «### Люди.», «### Места.», "
                    "«### Вопрос — ответ.», «### С чем вы пришли.», «### Можно или нельзя.» "
                    "и «### Тест.» с названием"
                )
            title_line = Line(child.line.file, child.line.number, block.group(2).strip())
            kazakh = _kazakh(child)
            if block.group(1) == "Тест":
                questions.append(parse_question(title_line, child.body, kazakh))
                continue
            _title(title_line, title_line.text)
            kind = _KINDS.get(block.group(1), CardKind.FAQ)
            parsed = parse_card(kind, title_line, child.body, kazakh, track_names=self._track_names)
            for person in parsed.people:
                if person.position.casefold() in positions:
                    person.line.fail(f"должность «{person.position}» в этом шаге уже есть")
                positions[person.position.casefold()] = person.position
                self._people.append(person.of_step(key))
            routes += parsed.routes
            self._photos += parsed.photos
            _limit(child.line, len(cards), MAX_CARDS_IN_STEP, "карточек в шаге")
            cards.append(parsed.card)
        if not cards:
            node.line.fail("в шаге нет ни одной карточки")
        for route in routes:
            if positions.get(route.position.casefold()) != route.position:
                route.line.fail(f"должности «{route.position}» в карточках «Люди» этого шага нет")
        total = sum(len(step.questions) for step in self._steps) + len(questions)
        _limit(node.line, total - 1, MAX_QUESTIONS, "вопросов теста")
        self._steps.append(
            Step(
                key=key,
                title=title,
                title_kk=title_kk,
                tracks=tracks,
                cards=tuple(cards),
                questions=tuple(questions),
            )
        )

    def _add_week(self, node: _Node) -> None:
        if node.body:
            node.body[0].fail("в «Первой неделе» — только дела: «### Дело. Название»")
        for child in node.children:
            task = _TASK.match(child.line.text)
            if task is None:
                child.line.fail("в «Первой неделе» — только дела: «### Дело. Название»")
            if child.children:
                child.children[0].line.fail("у дела перевод — строкой «Қазақша: …»")
            _limit(child.line, len(self._tasks), MAX_TASKS, "дел")
            title = _title(child.line, task.group(1))
            key, tracks, title_kk, day = self._attributes(child)
            self._tasks.append(
                WeekTask(key=key, title=title, title_kk=title_kk, tracks=tracks, day=day)
            )

    def _attributes(self, node: _Node) -> tuple[str, tuple[str, ...], str | None, int | None]:
        """Строки «Ключ:», «Для:», «Қазақша:», «День:» под заголовком шага или дела."""
        values: dict[str, str] = {}
        tracks: tuple[str, ...] = ()
        day: int | None = None
        for line in node.body:
            attribute = _ATTRIBUTE.match(line.text)
            if attribute is None:
                line.fail("под этим заголовком — только «Ключ:», «Для:», «Қазақша:» и «День:»")
            name, value = attribute.group(1), attribute.group(2).strip()
            if name in values:
                line.fail(f"вторая строка «{name}:»")
            values[name] = _title(line, value)
            if name == "Ключ":
                self._take_key(line, value)
            elif name == "Для":
                tracks = self._track_names(line, value)
            elif name == "День":
                if value not in {str(number) for number in range(1, WEEK_DAYS + 1)}:
                    line.fail(f"день — число от 1 до {WEEK_DAYS}")
                day = int(value)
        if "Ключ" not in values:
            node.line.fail("нет строки «Ключ: …» — короткого слова латиницей")
        return values["Ключ"], tracks, values.get("Қазақша"), day

    def _track_names(self, line: Line, value: str) -> tuple[str, ...]:
        """«Зал, Кухня» → названия дорожек и мест, как они объявлены."""
        names: list[str] = []
        for name in _names(value):
            track = self._tracks.get(name.casefold())
            if track is None:
                line.fail(f"дорожки «{name}» нет — объявите её строкой «Дорожка: {name}»")
            names.append(track.name)
        return tuple(names)

    def _take_key(self, line: Line, key: str) -> None:
        if not _KEY.match(key):
            line.fail("ключ — латинские буквы в нижнем регистре, цифры и дефис, до 40 знаков")
        if key in self._keys:
            line.fail(f"ключ «{key}» уже занят")
        self._keys.add(key)


def _kazakh(node: _Node) -> tuple[Line, list[Line]] | None:
    """Блок «#### Қазақша.» под карточкой или вопросом: строка заголовка и текст."""
    if not node.children:
        return None
    block, *extra = node.children
    title = _KAZAKH.match(block.line.text)
    if title is None:
        block.line.fail("под карточкой бывает только «#### Қазақша. Тақырып»")
    if extra:
        extra[0].line.fail("второй блок «Қазақша» под одной карточкой")
    return Line(block.line.file, block.line.number, title.group(1).strip()), block.body


def _names(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(name.strip() for name in value.split(",") if name.strip()))


def _title(line: Line, value: str, limit: int = MAX_TITLE_CHARS) -> str:
    value = value.strip()
    if not value:
        line.fail("после двоеточия пусто")
    if len(value) > limit:
        line.fail(f"длиннее {limit} знаков — сократите")
    return value


def _limit(line: Line, count: int, limit: int, what: str) -> None:
    if count >= limit:
        line.fail(f"{what} больше {limit}")
