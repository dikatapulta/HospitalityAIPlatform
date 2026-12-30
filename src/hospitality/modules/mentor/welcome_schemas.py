"""Pydantic-схемы границ Welcome-тренинга (spec 0118, R-6). Сам курс — `welcome_course.py`."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from hospitality.modules.mentor.models import LearnerLanguage
from hospitality.modules.mentor.translations import TranslationCheckRead, short_code
from hospitality.modules.mentor.welcome_course import (
    Block,
    CardKind,
    Choice,
    FaqItem,
    WelcomeCourse,
)


class _Read(BaseModel):
    model_config = ConfigDict(frozen=True)


class WelcomeLearner(_Read):
    """Сотрудник глазами курса: службы и начало членства отдаёт кабинет."""

    user_id: uuid.UUID
    service_keys: frozenset[str] = frozenset()
    joined_at: AwareDatetime


class LineRole(enum.StrEnum):
    """Что это за строка листа перевода: носителю важно, запрет перед ним или верный ответ."""

    COURSE = "course"  # название курса
    GREETING = "greeting"
    TRACK = "track"  # кем работает
    PLACE = "place"  # где работает
    STEP = "step"
    CARD = "card"
    TEXT = "text"
    REMEMBER = "remember"
    BAN = "ban"
    ALLOWED = "allowed"  # «Можно или нельзя»: можно
    DENIED = "denied"
    QUESTION = "question"
    RIGHT = "right"
    WRONG = "wrong"
    WHY = "why"
    TASK = "task"


class TranslationLine(_Read):
    """Строка листа: русский текст и казахский рядом; `kk` пуст — перевода нет."""

    role: LineRole
    ru: str
    kk: str | None


class WelcomeTranslation(_Read):
    """Шаг или дела первой недели в списке переводов (§8). `digest` пуст — переведено не всё."""

    unit: str  # `START_UNIT`, ключ шага или `WEEK_UNIT`
    title: str
    digest: str | None
    check: TranslationCheckRead | None
    lines: tuple[TranslationLine, ...]
    numbers_differ: bool  # числа двух текстов разные — предупреждение, не запрет

    @property
    def code(self) -> str:
        return short_code(self.digest) if self.digest else ""


class WelcomeUpload(_Read):
    """Итог загрузки архива — менеджеру (§3, §9)."""

    edition: int
    title: str
    step_count: int
    question_count: int
    task_count: int
    # Должности, где имя или фото меняли в кабинете: архив их не тронул.
    kept_positions: tuple[str, ...]
    # Должности, чья правка кабинета пропала: в новом курсе такого места нет — ушло или
    # названо иначе, и тогда имя и фото на нём снова из архива.
    lost_positions: tuple[str, ...]
    unused_files: tuple[str, ...]  # лежали в архиве, но курс их не называет


class WelcomeCourseRead(_Read):
    """Загруженный курс и его настройки — менеджеру."""

    edition: int
    course: WelcomeCourse = Field(validation_alias="document")
    show_to_joined_since: datetime | None
    uploaded_at: datetime
    uploaded_by_user_id: uuid.UUID | None


class WelcomePerson(_Read):
    """Человек карточки «Люди»; `full_name` пуст — должность без имени."""

    id: uuid.UUID
    step_key: str
    position: str
    full_name: str | None
    photo_file_id: uuid.UUID | None
    edited: bool


class WelcomePersonEdit(_Read):
    """Новое имя на месте. Имя сменилось, а фото не прислали — прежнее фото уходит: чужое
    лицо под новым именем было бы неправдой."""

    full_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ] = Field(pattern=r"^[^\x00-\x1f\x7f]+$")
    drop_photo: bool = False


class StepStatus(enum.StrEnum):
    DONE = "done"
    CURRENT = "current"  # первый непройденный — с него продолжить
    AHEAD = "ahead"


class WelcomeStepState(_Read):
    key: str
    number: int  # «шаг 3 из 7» — среди своих
    title: str
    status: StepStatus
    updated: bool  # пройден, но с тех пор текст сменился
    card: int  # где остановился, с нуля
    card_count: int


class WelcomeTestState(_Read):
    """Тест в списке шагов: вопросов нет — теста нет."""

    question_count: int
    open: bool  # все свои шаги пройдены
    passed: bool
    last_percent: int | None


class WelcomeTaskState(_Read):
    key: str
    title: str
    day: int | None
    done_at: datetime | None
    confirmed_at: datetime | None
    confirmed_by_user_id: uuid.UUID | None


class WelcomeTrackOption(_Read):
    """Вариант ответа на экране начала: кем работает или, `place`, где."""

    name: str  # что выбрал — по-русски, как в курсе
    label: str  # что показать — на языке начала курса (§8)
    place: bool
    photo_file_id: uuid.UUID | None


class WelcomeRead(_Read):
    """Курс сотрудника: его шаги, тест и первая неделя. Название, приветствие и дорожки — на
    казахском, когда лист «Начало» проверен и сотрудник выбрал казахский (§8)."""

    title: str
    greeting: str
    photo_file_id: uuid.UUID | None
    language: LearnerLanguage
    offers_kazakh: bool  # переключатель: есть проверенный перевод или выбран казахский (§8)
    track_options: tuple[WelcomeTrackOption, ...]
    tracks: tuple[str, ...]
    ask_track: bool  # дорожку должен назвать человек: до ответа видны не все его шаги
    steps: tuple[WelcomeStepState, ...]
    test: WelcomeTestState
    tasks: tuple[WelcomeTaskState, ...]
    started_at: datetime | None
    passed_at: datetime | None


class CardPerson(_Read):
    position: str
    topics: str
    full_name: str | None
    photo_file_id: uuid.UUID | None
    mine: bool  # человек дорожки сотрудника


class CardPlace(_Read):
    name: str
    floor: str
    hours: str
    photo_file_id: uuid.UUID | None
    mine: bool  # место работы сотрудника: название — то же, что у его «Место:»


class CardRoute(_Read):
    """«С чем вы пришли»: вопрос и один человек, к которому идти."""

    question: str
    note: str
    person: CardPerson


class WelcomeCardRead(_Read):
    """Карточка на языке показа; заполнены поля своего вида."""

    kind: CardKind
    title: str
    photo_file_id: uuid.UUID | None
    blocks: tuple[Block, ...]
    people: tuple[CardPerson, ...]
    places: tuple[CardPlace, ...]
    faq: tuple[FaqItem, ...]
    routes: tuple[CardRoute, ...]
    choices: tuple[Choice, ...]


class WelcomeStepRead(_Read):
    """Шаг целиком. `language` — на каком языке показан; `in_russian_note` — сотрудник выбрал
    казахский, а проверенного перевода шага нет (§8)."""

    state: WelcomeStepState
    language: LearnerLanguage
    in_russian_note: bool
    digest: str  # вернуть в `finish_welcome_step`: какой текст прочитан
    cards: tuple[WelcomeCardRead, ...]


class WelcomeQuestionRead(_Read):
    """Вопрос до ответа — верного варианта здесь нет."""

    text: str
    options: tuple[str, ...]


class WelcomeStepLink(_Read):
    key: str
    title: str


class WelcomeTestRead(_Read):
    """Попытка теста: `turn` — номер открытого вопроса с нуля, у законченной — их число."""

    attempt_id: uuid.UUID
    turn: int
    question_count: int
    question: WelcomeQuestionRead | None
    percent: int | None
    passed: bool | None
    pass_percent: int
    review_steps: tuple[WelcomeStepLink, ...]  # у законченной — шаги, где ошибся


class WelcomeAnswer(_Read):
    """Разбор ответа: верный вариант, «Почему» и шаг, где об этом сказано."""

    correct: bool
    correct_option: int
    explanation: str
    step: WelcomeStepLink
    test: WelcomeTestRead


class WelcomeLearnerSummary(_Read):
    """Строка менеджера (§7): где сотрудник, без рейтинга и места."""

    user_id: uuid.UUID
    due: bool  # назначен или новичок, и курс ещё не пройден
    started_at: datetime | None
    tracks: tuple[str, ...]
    ask_track: bool
    steps_done: int
    step_count: int
    current_step: str | None  # название шага, на котором стоит
    attempt_count: int  # законченные попытки теста
    question_count: int  # вопросы теста на своих шагах; нет — курс пройден после шагов
    test_passed: bool
    # Ставит действие самого сотрудника: всё пройдено, а отметки ещё нет — после правки
    # дорожек менеджером или новой редакции, до его следующего входа в тренинг.
    passed_at: datetime | None
    tasks: tuple[WelcomeTaskState, ...]  # дела первой недели — по-русски

    @property
    def tasks_done(self) -> int:
        return sum(task.done_at is not None for task in self.tasks)

    @property
    def tasks_confirmed(self) -> int:
        return sum(task.confirmed_at is not None for task in self.tasks)

    @property
    def tasks_waiting(self) -> int:
        return self.tasks_done - self.tasks_confirmed
