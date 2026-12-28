"""Курс Welcome-тренинга: дерево после разбора архива (spec 0118 §3–4, §6, §8).

Лежит в `mentor_welcome_courses.document` целиком и читается этими же схемами. Имён и фото
людей здесь нет: в курсе только должность и «с чем обращаться», человек — строка
`mentor_welcome_people` (§9). Разметка файлов — `welcome_markup.py`.
"""

from __future__ import annotations

import enum
import hashlib
import json
from collections.abc import Collection, Iterable
from typing import Final

from pydantic import BaseModel, ConfigDict

# Дела первой недели проверяет носитель одним листом (§8): их отметка — под этим ключом,
# шаг с таким ключом разбор не принимает.
WEEK_UNIT: Final = "first-week"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CardKind(enum.StrEnum):
    TEXT = "text"
    PEOPLE = "people"
    PLACES = "places"
    FAQ = "faq"


class BlockKind(enum.StrEnum):
    PARAGRAPH = "paragraph"
    ITEM = "item"
    REMEMBER = "remember"


class Block(_Frozen):
    kind: BlockKind
    text: str


class PersonSlot(_Frozen):
    """Место в карточке «Люди»: должность и вопросы. Кто на нём — `mentor_welcome_people`."""

    position: str
    topics: str


class Place(_Frozen):
    name: str
    floor: str
    hours: str


class FaqItem(_Frozen):
    question: str
    answer: str


class CardText(_Frozen):
    """Карточка на одном языке; заполнены блоки своего вида."""

    title: str
    blocks: tuple[Block, ...] = ()
    people: tuple[PersonSlot, ...] = ()
    places: tuple[Place, ...] = ()
    faq: tuple[FaqItem, ...] = ()

    @property
    def shape(self) -> tuple[tuple[BlockKind, ...], int, int, int]:
        """Устройство текста: у перевода оно то же (§8)."""
        kinds = tuple(block.kind for block in self.blocks)
        return kinds, len(self.people), len(self.places), len(self.faq)


class Card(_Frozen):
    kind: CardKind
    ru: CardText
    kk: CardText | None = None
    photo: str | None = None  # имя файла в архиве
    place_photos: tuple[str | None, ...] = ()  # по местам карточки, того же порядка


class QuestionText(_Frozen):
    text: str
    options: tuple[str, ...]
    explanation: str


class Question(_Frozen):
    ru: QuestionText
    kk: QuestionText | None = None
    correct: int  # номер верного варианта с нуля


class Step(_Frozen):
    key: str
    title: str
    title_kk: str | None = None
    tracks: tuple[str, ...] = ()  # пусто — всем
    cards: tuple[Card, ...]
    questions: tuple[Question, ...] = ()

    @property
    def digest(self) -> str:
        """Отпечаток прочитанного — русского текста карточек (§6): фото, люди, дорожки, вопросы
        теста и перевод пометки «обновился» не дают."""
        return _digest([self.title, [card.ru.model_dump(mode="json") for card in self.cards]])

    @property
    def translated(self) -> bool:
        """Переведён целиком: название, каждая карточка и каждый вопрос."""
        return (
            self.title_kk is not None
            and all(card.kk is not None for card in self.cards)
            and all(question.kk is not None for question in self.questions)
        )

    @property
    def pair_digest(self) -> str | None:
        """Отпечаток пары текстов — за него держится «Перевод проверен» (spec 0116 §4);
        перевод не целиком — `None`."""
        if not self.translated:
            return None
        texts = [text.model_dump(mode="json") for c in self.cards for text in (c.ru, c.kk) if text]
        questions = [question.model_dump(mode="json") for question in self.questions]
        return _digest([self.title, self.title_kk, texts, questions])


class WeekTask(_Frozen):
    key: str
    title: str
    title_kk: str | None = None
    tracks: tuple[str, ...] = ()


class Track(_Frozen):
    name: str
    service_keys: tuple[str, ...] = ()


class WelcomeCourse(_Frozen):
    title: str
    tracks: tuple[Track, ...] = ()
    steps: tuple[Step, ...]
    tasks: tuple[WeekTask, ...] = ()

    @property
    def track_names(self) -> tuple[str, ...]:
        return tuple(track.name for track in self.tracks)

    @property
    def week_pair_digest(self) -> str | None:
        """`Step.pair_digest` для дел первой недели — одним листом; дел нет — `None`."""
        if not self.tasks or any(task.title_kk is None for task in self.tasks):
            return None
        return _digest([[task.title, task.title_kk] for task in self.tasks])

    @property
    def pair_digests(self) -> dict[str, str]:
        """Что можно проверять: ключ шага или `WEEK_UNIT` → отпечаток пары."""
        digests = {step.key: step.pair_digest for step in self.steps}
        digests[WEEK_UNIT] = self.week_pair_digest
        return {unit: digest for unit, digest in digests.items() if digest is not None}

    @property
    def image_names(self) -> tuple[str, ...]:
        """Фото карточек и мест без повторов, по порядку курса; фото людей — не здесь."""
        names = [
            name
            for step in self.steps
            for card in step.cards
            for name in (card.photo, *card.place_photos)
            if name is not None
        ]
        return tuple(dict.fromkeys(names))

    def steps_for(self, tracks: Collection[str]) -> tuple[Step, ...]:
        return tuple(step for step in self.steps if _is_for(step.tracks, tracks))

    def tasks_for(self, tracks: Collection[str]) -> tuple[WeekTask, ...]:
        return tuple(task for task in self.tasks if _is_for(task.tracks, tracks))


class TrackChoice(_Frozen):
    """Дорожки сотрудника (§4). `ask` — выбрать должен человек: видны только общие шаги."""

    tracks: tuple[str, ...]
    ask: bool


def resolve_tracks(
    course: WelcomeCourse, *, chosen: Collection[str] | None, service_keys: Collection[str]
) -> TrackChoice:
    """Чья дорожка (§4): выбранное человеком, затем дорожки его служб, иначе — вопрос.

    Выбранные дорожки, которых в новой редакции нет, отброшены; не осталось ни одной из
    непустого выбора — выбора как не было. Выбор «ни одной» (пустой) — тоже выбор. Служба ни
    на одну не ведёт: у всех дорожек службы названы — человек не на дорожке, иначе спросить.
    """
    if chosen is not None:
        known = tuple(name for name in course.track_names if name in chosen)
        if known or not chosen:
            return TrackChoice(tracks=known, ask=False)
    own = [
        [track.name for track in course.tracks if key in track.service_keys] for key in service_keys
    ]
    if any(len(names) > 1 for names in own):
        return TrackChoice(tracks=(), ask=True)
    matched = {name for names in own for name in names}
    if matched:
        tracks = tuple(name for name in course.track_names if name in matched)
        return TrackChoice(tracks=tracks, ask=False)
    return TrackChoice(tracks=(), ask=any(not track.service_keys for track in course.tracks))


def questions_of(steps: Iterable[Step]) -> list[tuple[Step, Question]]:
    """Вопросы теста по порядку шагов — вместе с шагом, куда ведёт ошибка (§7)."""
    return [(step, question) for step in steps for question in step.questions]


def questions_digest(steps: Iterable[Step]) -> str:
    """Отпечаток набора вопросов: сменился посреди попытки — тест начинается заново (§7)."""
    return _digest(
        [
            [step.key, question.ru.model_dump(mode="json"), question.correct]
            for step, question in questions_of(steps)
        ]
    )


def _is_for(own: Collection[str], tracks: Collection[str]) -> bool:
    return not own or any(name in tracks for name in own)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()
