"""Содержимое карточки и вопроса теста в разметке курса (spec 0118 §3, §8).

Заголовки, шаги и дорожки разбирает `welcome_markup.py`; здесь — строки под «###» и под
«#### Қазақша.». Казахский текст обязан иметь то же устройство, что русский: столько же
строк, людей, мест, пар и вариантов, и верный вариант — на том же месте.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Final, NoReturn

from hospitality.modules.mentor.codex import CodexMarkupError
from hospitality.modules.mentor.welcome_course import (
    Block,
    BlockKind,
    Card,
    CardKind,
    CardText,
    Choice,
    FaqItem,
    PersonSlot,
    Place,
    Question,
    QuestionText,
    Route,
)

# Карточка — экран телефона с крупным текстом: длиннее новичок не дочитает.
MAX_CARD_CHARS: Final = 1500
MAX_OPTIONS: Final = 6
MAX_NAME_CHARS: Final = 120
MAX_LABEL_CHARS: Final = 60  # левая колонка пункта: время, число или короткая фраза

_ITEM = re.compile(r"^[-–—•]\s+(.+)$")
_OPTION = re.compile(r"^([+\-–—])\s+(.+)$")
_PHOTO = re.compile(r"^Фото:\s*(.*)$")
_PHOTO_NAME = re.compile(r"^[^/\\:*?\"<>|]+\.(jpe?g|png|webp)$", re.IGNORECASE)
_REMEMBER = re.compile(r"^(?:Запомните|Запомни|Есте сақта):\s*(.+)$")
_BAN = re.compile(r"^!\s*(.+)$")
_PHONE = re.compile(r"^Телефон:\s*(.*)$")
_PHONE_NUMBER = re.compile(r"^\+?\d[\d ()-]{1,24}$")
_QUESTION = {False: re.compile(r"^В:\s*(.+)$"), True: re.compile(r"^С:\s*(.+)$")}
_ANSWER = {False: re.compile(r"^О:\s*(.+)$"), True: re.compile(r"^Ж:\s*(.+)$")}
_WHY = {False: re.compile(r"^Почему:\s*(.+)$"), True: re.compile(r"^Неге:\s*(.+)$")}


class WelcomeMarkupError(CodexMarkupError):
    """Ошибка разметки курса: файл, строка и что не так — текст для менеджера."""


@dataclass(frozen=True)
class Line:
    file: str
    number: int
    text: str

    def fail(self, problem: str) -> NoReturn:
        raise WelcomeMarkupError(self.file, self.number, problem)


@dataclass(frozen=True)
class PhotoRef:
    """Где в курсе названо фото; `name` — в нижнем регистре, как имена архива после загрузки."""

    name: str
    line: Line


@dataclass(frozen=True)
class PersonSeed:
    """Человек карточки «Люди» по архиву; `full_name` пуст — должность без имени."""

    position: str
    full_name: str | None
    photo: str | None
    line: Line
    step_key: str = ""

    def of_step(self, step_key: str) -> PersonSeed:
        return replace(self, step_key=step_key)


@dataclass(frozen=True)
class RouteRef:
    """Должность из «С чем вы пришли»: она обязана стоять в карточках «Люди» того же шага."""

    position: str
    line: Line


@dataclass(frozen=True)
class ParsedCard:
    card: Card
    people: tuple[PersonSeed, ...] = ()
    photos: tuple[PhotoRef, ...] = ()
    routes: tuple[RouteRef, ...] = ()


type Kazakh = tuple[Line, list[Line]] | None
type TrackNames = Callable[[Line, str], tuple[str, ...]]  # «Зал, Кухня» → объявленные дорожки


def parse_card(
    kind: CardKind,
    title: Line,
    body: Sequence[Line],
    kazakh: Kazakh = None,
    *,
    track_names: TrackNames,
) -> ParsedCard:
    """Карточка вида `kind`: `title` — строка заголовка, `body` — строки под ней."""
    reader = _CardReader(kind, track_names)
    ru = reader.read(title, body, kk=False)
    kk = None
    if kazakh is not None:
        kk_title, kk_body = kazakh
        kk = reader.read(kk_title, kk_body, kk=True)
        if kk.shape != ru.shape:
            kk_title.fail("в казахском тексте не те же строки, что в русском, или не столько же")
    card = Card(
        kind=kind,
        ru=ru,
        kk=kk,
        photo=reader.photo,
        place_photos=tuple(reader.place_photos),
        people_tracks=tuple(reader.people_tracks),
    )
    return ParsedCard(card, tuple(reader.people), tuple(reader.photos), tuple(reader.routes))


class _CardReader:
    def __init__(self, kind: CardKind, track_names: TrackNames) -> None:
        self.kind = kind
        self._track_names = track_names
        self.photo: str | None = None
        self.place_photos: list[str | None] = []
        self.people: list[PersonSeed] = []
        self.people_tracks: list[tuple[str, ...]] = []
        self.photos: list[PhotoRef] = []
        self.routes: list[RouteRef] = []
        self._route_positions: list[tuple[str, ...]] = []

    def read(self, title: Line, body: Sequence[Line], *, kk: bool) -> CardText:
        if not body:
            title.fail("под заголовком нет текста")
        if sum(len(line.text) for line in body) > MAX_CARD_CHARS:
            title.fail(f"текст длиннее {MAX_CARD_CHARS} знаков — разделите на две карточки")
        if self.kind is CardKind.FAQ:
            return CardText(title=title.text, faq=_faq(title, body, kk=kk))
        if self.kind is CardKind.PEOPLE:
            return CardText(title=title.text, people=tuple(self._person(x, kk=kk) for x in body))
        if self.kind is CardKind.PLACES:
            return CardText(title=title.text, places=tuple(self._place(x, kk=kk) for x in body))
        if self.kind is CardKind.ROUTES:
            routes = (self._route(row, x, kk=kk) for row, x in enumerate(body))
            return CardText(title=title.text, routes=tuple(routes))
        if self.kind is CardKind.CHOICES:
            return CardText(title=title.text, choices=tuple(_choice(x, kk=kk) for x in body))
        blocks = [block for line in body if (block := self._block(line, kk=kk)) is not None]
        if not blocks:
            title.fail("под заголовком нет текста")
        return CardText(title=title.text, blocks=tuple(blocks))

    def _block(self, line: Line, *, kk: bool) -> Block | None:
        if photo := _PHOTO.match(line.text):
            if kk:
                line.fail("фото у карточки одно на оба языка — оно стоит в русском тексте")
            if self.photo is not None:
                line.fail("у карточки второе «Фото:» — сделайте две карточки")
            self.photo = self._photo(line, photo.group(1))
            return None
        if remember := _REMEMBER.match(line.text):
            return Block(kind=BlockKind.REMEMBER, text=remember.group(1))
        if phone := _PHONE.match(line.text):
            return _phone(line, phone.group(1))
        return _step(line) or Block(kind=BlockKind.PARAGRAPH, text=line.text)

    def _person(self, line: Line, *, kk: bool) -> PersonSlot:
        if kk:
            position, topics = _cells(line, 2, 2, "«- Лауазымы | Қандай сұрақпен»")
            return PersonSlot(position=position, topics=topics)
        form = "«- Должность | Имя Фамилия | С чем обращаться | photo.jpg | Зал»"
        position, full_name, topics, photo, tracks = _cells(line, 3, 5, form)
        if len(position) > MAX_NAME_CHARS or len(full_name) > MAX_NAME_CHARS:
            line.fail(f"должность и имя — до {MAX_NAME_CHARS} знаков")
        if not topics:
            line.fail(f"не сказано, с чем обращаться; строка — {form}")
        name = self._photo(line, photo) if photo else None
        if name and not full_name:
            line.fail("фото без имени: впишите имя или уберите фото")
        self.people.append(PersonSeed(position, full_name or None, name, line))
        self.people_tracks.append(self._track_names(line, tracks))
        return PersonSlot(position=position, topics=topics)

    def _place(self, line: Line, *, kk: bool) -> Place:
        if kk:
            name, floor, hours = _cells(line, 1, 3, "«- Атауы | Қабат | Уақыты»")
            return Place(name=name, floor=floor, hours=hours)
        name, floor, hours, photo = _cells(line, 1, 4, "«- Название | Этаж | Часы | photo.jpg»")
        self.place_photos.append(self._photo(line, photo) if photo else None)
        return Place(name=name, floor=floor, hours=hours)

    def _route(self, row: int, line: Line, *, kk: bool) -> Route:
        if kk:
            question, note = _cells(line, 1, 2, "«- Сұрақ | Не істеу керек»")
            known = self._route_positions[row : row + 1] or [()]  # лишнюю строку назовёт `shape`
            return Route(question=question, positions=known[0], note=note)
        form = "«- Вопрос | Должность из «Люди» | Что сделать»"
        question, positions, note = _cells(line, 2, 3, form)
        names = tuple(dict.fromkeys(name.strip() for name in positions.split(",") if name.strip()))
        if not names:
            line.fail(f"не сказано, к кому идти; строка — {form}")
        self.routes += [RouteRef(name, line) for name in names]
        self._route_positions.append(names)
        return Route(question=question, positions=names, note=note)

    def _photo(self, line: Line, value: str) -> str:
        ref = photo_ref(line, value)
        self.photos.append(ref)
        return ref.name


def photo_ref(line: Line, value: str) -> PhotoRef:
    """Имя файла из архива; адрес и путь — ошибка: картинки берутся только оттуда."""
    value = value.strip()
    if not _PHOTO_NAME.match(value):
        line.fail("фото — имя файла из архива: lobby.jpg (JPG, PNG или WebP), а не адрес")
    return PhotoRef(value.casefold(), line)


def _step(line: Line) -> Block | None:
    """«- пункт», «- слева | пункт» и «! чего не делать»; иначе — `None`."""
    if ban := _BAN.match(line.text):
        return Block(kind=BlockKind.BAN, text=ban.group(1))
    item = _ITEM.match(line.text)
    if item is None:
        return None
    label, bar, text = (part.strip() for part in item.group(1).partition("|"))
    if not bar:
        return Block(kind=BlockKind.ITEM, text=label)
    if not label or not text or "|" in text:
        line.fail("пункт с колонкой — «- 08:45 | Переодеться»: одна «|», обе части не пусты")
    if len(label) > MAX_LABEL_CHARS:
        line.fail(f"слева от «|» — до {MAX_LABEL_CHARS} знаков")
    return Block(kind=BlockKind.ITEM, text=text, label=label)


def _phone(line: Line, value: str) -> Block:
    number, _, owner = (part.strip() for part in value.partition("|"))
    if not _PHONE_NUMBER.match(number) or not owner or "|" in owner:
        line.fail("номер — «Телефон: 112 | Единая служба спасения»")
    return Block(kind=BlockKind.PHONE, text=owner, label=number)


def _choice(line: Line, *, kk: bool) -> Choice:
    form = "«+ Можно | почему»" if not kk else "«+ Болады | неге»"
    option = _OPTION.match(line.text)
    if option is None:
        line.fail(f"здесь ждём строки {form} и «- …»")
    text, bar, why = (part.strip() for part in option.group(2).partition("|"))
    if not bar or not text or not why or "|" in why:
        line.fail(f"в строке нет объяснения; строка — {form}")
    return Choice(text=text, allowed=option.group(1) == "+", why=why)


def parse_question(title: Line, body: Sequence[Line], kazakh: Kazakh = None) -> Question:
    """Вопрос теста: заголовок — сам вопрос, под ним варианты и «Почему:»."""
    ru, correct = _question(title, body, kk=False)
    if kazakh is None:
        return Question(ru=ru, correct=correct)
    kk_title, kk_body = kazakh
    kk, kk_correct = _question(kk_title, kk_body, kk=True)
    if len(kk.options) != len(ru.options) or kk_correct != correct:
        kk_title.fail("казахские варианты — столько же и в том же порядке, что русские")
    return Question(ru=ru, kk=kk, correct=correct)


def _question(title: Line, body: Sequence[Line], *, kk: bool) -> tuple[QuestionText, int]:
    options: list[str] = []
    correct: list[int] = []
    why = ""
    for line in body:
        if option := _OPTION.match(line.text):
            if why:
                line.fail("варианты ответа — до строки «Почему: …»")
            if option.group(1) == "+":
                correct.append(len(options))
            options.append(option.group(2))
        elif explanation := _WHY[kk].match(line.text):
            if why:
                line.fail("у вопроса второе объяснение")
            why = explanation.group(1)
        else:
            word = "Неге" if kk else "Почему"
            line.fail(f"в вопросе теста — «+ верный», «- неверный» и «{word}: …»")
    if not 2 <= len(options) <= MAX_OPTIONS:
        title.fail(f"вариантов ответа — от 2 до {MAX_OPTIONS}")
    if len(correct) != 1:
        title.fail("верный вариант («+») у вопроса ровно один")
    if len(set(options)) != len(options):
        title.fail("два одинаковых варианта ответа")
    if not why:
        title.fail(f"у вопроса нет строки «{'Неге' if kk else 'Почему'}: …»")
    if len(title.text) + sum(len(line.text) for line in body) > MAX_CARD_CHARS:
        title.fail(f"вопрос с вариантами длиннее {MAX_CARD_CHARS} знаков — сократите")
    return QuestionText(text=title.text, options=tuple(options), explanation=why), correct[0]


def _faq(title: Line, body: Sequence[Line], *, kk: bool) -> tuple[FaqItem, ...]:
    """Пары «В:» и «О:»; под ответом — пункты и запреты, это раскрывающаяся ситуация."""
    asks, answers = ("С", "Ж") if kk else ("В", "О")
    items: list[FaqItem] = []
    question = ""
    for line in body:
        if not question and items and (step := _step(line)):
            last = items[-1]
            items[-1] = last.model_copy(update={"steps": (*last.steps, step)})
            continue
        pattern = _ANSWER[kk] if question else _QUESTION[kk]
        match = pattern.match(line.text)
        if match is None:
            line.fail(f"здесь ждём строку «{answers if question else asks}: …»")
        if question:
            items.append(FaqItem(question=question, answer=match.group(1)))
            question = ""
        else:
            question = match.group(1)
    if question:
        title.fail(f"у последнего вопроса нет ответа «{answers}: …»")
    return tuple(items)


def _cells(line: Line, least: int, most: int, form: str) -> list[str]:
    """Ячейки строки «- a | b | c», добитые пустыми до `most`; первая обязательна."""
    item = _ITEM.match(line.text)
    cells = [cell.strip() for cell in item.group(1).split("|")] if item else []
    if not least <= len(cells) <= most or not cells[0]:
        line.fail(f"строка — {form}")
    return cells + [""] * (most - len(cells))
