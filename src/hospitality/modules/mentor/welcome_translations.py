"""Проверка казахского текста Welcome-тренинга (spec 0118 §8) — отметка spec 0116 §4.

Проверяют шаг целиком (карточки и вопросы), начало курса (название, приветствие, дорожки и
места) и дела первой недели — каждое своим листом. Таблица отметок
общая с кодексом: она держится за отпечаток пары текстов и не знает, чьи они. Снимает отметку
`translations.unmark_translation(digest)`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date

from hospitality.modules.mentor.translations import (
    ERR_MENTOR_TRANSLATION_UNAVAILABLE,
    TranslationCheckRead,
    _checks,
    numbers_in,
    store_check,
)
from hospitality.modules.mentor.welcome_course import (
    START_UNIT,
    WEEK_UNIT,
    Block,
    BlockKind,
    CardText,
    QuestionText,
    Step,
    WelcomeCourse,
)
from hospitality.modules.mentor.welcome_schemas import (
    LineRole,
    TranslationLine,
    WelcomeTranslation,
)
from hospitality.modules.mentor.welcome_store import require_course
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_WEEK_TITLE = "Первая неделя"
_START_TITLE = "Начало курса"
_BLOCK_ROLES = {BlockKind.REMEMBER: LineRole.REMEMBER, BlockKind.BAN: LineRole.BAN}

type _Line = tuple[LineRole, str]


async def welcome_translations() -> list[WelcomeTranslation]:
    """Начало курса, шаги по порядку и дела первой недели — с отметкой, если она стоит за этот
    текст."""
    async with session_scope() as session:
        _, course = await require_course(session)
        digests = course.pair_digests
        checks = await _checks(session, list(digests.values()))
    units = [(START_UNIT, _START_TITLE, _start_sheet(course))]
    units += [(step.key, step.title, _step_sheet(step)) for step in course.steps]
    if course.tasks:
        units.append((WEEK_UNIT, _WEEK_TITLE, _week_sheet(course)))
    return [
        WelcomeTranslation(
            unit=unit,
            title=title,
            digest=digests.get(unit),
            check=checks.get(digests.get(unit, "")),
            lines=tuple(lines),
            numbers_differ=unit in digests
            and numbers_in(*(line.ru for line in lines))
            != numbers_in(*(line.kk for line in lines)),
        )
        for unit, title, lines in units
    ]


def _step_sheet(step: Step) -> list[TranslationLine]:
    """Всё, что из шага прочитает сотрудник, строка к строке: устройство двух текстов карточки
    и вопроса сверил разбор (`CardText.shape`)."""
    sheet = [TranslationLine(role=LineRole.STEP, ru=step.title, kk=step.title_kk)]
    for card in step.cards:
        sheet += _paired(_card_lines(card.ru), _card_lines(card.kk) if card.kk else None)
    for question in step.questions:
        correct = question.correct
        sheet += _paired(
            _question_lines(question.ru, correct),
            _question_lines(question.kk, correct) if question.kk else None,
        )
    return sheet


def _start_sheet(course: WelcomeCourse) -> list[TranslationLine]:
    sheet = [TranslationLine(role=LineRole.COURSE, ru=course.title, kk=course.title_kk)]
    if course.greeting:
        sheet.append(
            TranslationLine(role=LineRole.GREETING, ru=course.greeting, kk=course.greeting_kk)
        )
    return sheet + [
        TranslationLine(
            role=LineRole.PLACE if track.place else LineRole.TRACK, ru=track.name, kk=track.name_kk
        )
        for track in course.tracks
    ]


def _week_sheet(course: WelcomeCourse) -> list[TranslationLine]:
    return [
        TranslationLine(role=LineRole.TASK, ru=task.title, kk=task.title_kk)
        for task in course.tasks
    ]


def _paired(ru: Iterator[_Line], kk: Iterator[_Line] | None) -> list[TranslationLine]:
    if kk is None:
        return [TranslationLine(role=role, ru=text, kk=None) for role, text in ru]
    return [
        TranslationLine(role=role, ru=text, kk=translated)
        for (role, text), (_, translated) in zip(ru, kk, strict=True)
    ]


def _card_lines(text: CardText) -> Iterator[_Line]:
    yield LineRole.CARD, text.title
    yield from _block_lines(text.blocks)
    for person in text.people:
        yield LineRole.TEXT, _cells(person.position, person.topics)
    for place in text.places:
        yield LineRole.TEXT, _cells(place.name, place.floor, place.hours)
    for item in text.faq:
        yield LineRole.QUESTION, item.question
        yield LineRole.TEXT, item.answer
        yield from _block_lines(item.steps)
    for route in text.routes:
        yield LineRole.QUESTION, _cells(route.question, route.note)
    for choice in text.choices:
        yield LineRole.ALLOWED if choice.allowed else LineRole.DENIED, choice.text
        yield LineRole.WHY, choice.why


def _block_lines(blocks: tuple[Block, ...]) -> Iterator[_Line]:
    for block in blocks:
        yield _BLOCK_ROLES.get(block.kind, LineRole.TEXT), _cells(block.label, block.text)


def _question_lines(text: QuestionText, correct: int) -> Iterator[_Line]:
    yield LineRole.QUESTION, text.text
    for number, option in enumerate(text.options):
        yield LineRole.RIGHT if number == correct else LineRole.WRONG, option
    yield LineRole.WHY, text.explanation


def _cells(*cells: str) -> str:
    """Ячейки строки одной строкой; пустые — на тех же местах у перевода — не пишутся."""
    return " · ".join(cell for cell in cells if cell)


async def mark_welcome_translation(
    unit: str,
    *,
    digest: str,
    checked_on: date,
    checker_title: str,
    marked_by_user_id: uuid.UUID,
) -> TranslationCheckRead:
    """«Перевод проверен» по подписанному листу. Текст с тех пор сменился или переведён не
    целиком — ERR-MENTOR-010, как у статьи кодекса."""
    async with session_scope() as session:
        _, course = await require_course(session)
        if course.pair_digests.get(unit) != digest:
            logger.warning(
                "mentor_welcome_translation_check_refused",
                error_code=ERR_MENTOR_TRANSLATION_UNAVAILABLE,
                unit=unit,
            )
            raise AppError(
                code=ERR_MENTOR_TRANSLATION_UNAVAILABLE,
                message=f"Welcome unit {unit} text has changed or is not fully translated",
                status_code=409,
            )
        stored = await store_check(
            session,
            digest,
            checked_on=checked_on,
            checker_title=checker_title,
            marked_by_user_id=marked_by_user_id,
        )
    logger.info("mentor_welcome_translation_checked", unit=unit)
    return stored
