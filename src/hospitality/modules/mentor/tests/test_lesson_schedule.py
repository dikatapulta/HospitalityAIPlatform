"""Правила «Урока дня» без БД (spec 0114 §4–5): таблица переходов, состав дня, сверка редакций."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from hospitality.modules.mentor.lesson_models import LessonStep
from hospitality.modules.mentor.lesson_schedule import (
    Progress,
    after_answer,
    article_digest,
    compose_lesson,
)
from hospitality.modules.mentor.lesson_upkeep import EditionArticle, compare_editions
from hospitality.modules.mentor.models import QuizGrade

TODAY = date(2026, 12, 25)
TOMORROW = TODAY + timedelta(days=1)
IN_TWO_DAYS = TODAY + timedelta(days=2)
IN_FOUR_WEEKS = TODAY + timedelta(days=28)

NEW, LEARNING, CONTROL, RETIRED = LessonStep
MISTAKE = (LEARNING, 0, IN_TWO_DAYS)


@pytest.mark.parametrize(
    ("step", "streak", "rule_first", "correct"),
    [
        (NEW, 0, True, (LEARNING, 1, TOMORROW)),
        (LEARNING, 0, True, (LEARNING, 1, TOMORROW)),
        (LEARNING, 1, False, (CONTROL, 2, IN_FOUR_WEEKS)),
        (CONTROL, 2, False, (RETIRED, 3, None)),
    ],
)
def test_every_row_of_the_table(
    step: LessonStep,
    streak: int,
    rule_first: bool,
    correct: tuple[LessonStep, int, date | None],
) -> None:
    """Строка таблицы §4: как показывается, верно, частично, неверно и «оценку не разобрать»."""
    progress = Progress(step, streak, TODAY)
    assert progress.rule_first is rule_first
    assert after_answer(progress, QuizGrade.CORRECT, on=TODAY) == correct
    assert after_answer(progress, QuizGrade.PARTIAL, on=TODAY) == MISTAKE
    assert after_answer(progress, QuizGrade.WRONG, on=TODAY) == MISTAKE
    assert after_answer(progress, None, on=TODAY) == (step, streak, TOMORROW)


def _due(days_ago: int = 0, step: LessonStep = LEARNING) -> Progress:
    return Progress(step, 0, TODAY - timedelta(days=days_ago))


def test_overdue_come_first_then_today_then_unseen() -> None:
    pool = ["1", "2", "3", "4"]
    progress = {"2": _due(), "4": _due(days_ago=3)}
    assert compose_lesson(pool, progress, on=TODAY) == ["4", "2", "1"]


def test_no_more_than_two_new_a_day() -> None:
    assert compose_lesson(["1", "2", "3", "4"], {}, on=TODAY) == ["1", "2"]
    assert compose_lesson(["1", "2", "3", "4"], {"4": _due()}, on=TODAY) == ["4", "1", "2"]


def test_rewritten_article_goes_by_its_date_and_counts_as_new() -> None:
    """Переписанные правила читают заново — их тоже не больше двух за день."""
    rewritten = {n: _due(step=NEW) for n in ("1", "2", "3")}
    assert compose_lesson(["1", "2", "3", "4"], rewritten, on=TODAY) == ["1", "2"]
    later = {"4": Progress(LEARNING, 1, TODAY), "3": _due(step=NEW)}
    assert compose_lesson(["1", "2", "3", "4"], later, on=TODAY) == ["3", "4", "1"]


def test_two_days_shift_when_the_lesson_is_full() -> None:
    """«Через 2 дня» — самый ранний день: мест нет — статья ждёт следующего урока."""
    after_mistake = after_answer(_due(), QuizGrade.WRONG, on=TODAY)
    pool = ["1", "2", "3", "4"]
    progress = {
        "1": after_mistake,
        "2": Progress(LEARNING, 1, TOMORROW),
        "3": Progress(LEARNING, 1, TOMORROW),
        "4": Progress(CONTROL, 2, TODAY),
    }
    assert "1" not in compose_lesson(pool, progress, on=TOMORROW)
    assert compose_lesson(pool, progress, on=IN_TWO_DAYS) == ["4", "2", "3"]
    answered = {**progress, **dict.fromkeys(("2", "3", "4"), Progress(RETIRED, 3, None))}
    assert compose_lesson(pool, answered, on=IN_TWO_DAYS + timedelta(days=1)) == ["1"]


def test_nothing_to_show() -> None:
    progress = {"1": Progress(RETIRED, 3, None), "2": Progress(CONTROL, 2, TOMORROW)}
    assert compose_lesson(["1", "2"], progress, on=TODAY) == []
    assert compose_lesson([], {}, on=TODAY) == []


def test_digest_covers_title_body_and_source() -> None:
    digest = article_digest("Встреча", "Текст", "Стандарт")
    assert len(digest) == 64 and digest == article_digest("Встреча", "Текст", "Стандарт")
    others = {
        article_digest("Встреча гостя", "Текст", "Стандарт"),
        article_digest("Встреча", "Текст.", "Стандарт"),
        article_digest("Встреча", "Текст", "Стандарт 2"),
        article_digest("Встреча", "ТекстСтандарт", ""),
    }
    assert len(others) == 4 and digest not in others


def _edition(*articles: tuple[str, str, str]) -> list[EditionArticle]:
    return [EditionArticle(*article) for article in articles]


def test_edition_rules_one_to_four() -> None:
    change = compare_editions(
        _edition(
            ("1", "Остаётся", "a"),
            ("2", "Переезжает", "b"),
            ("3", "Переписана", "c"),
            ("4", "Пропала", "d"),
            ("5", "Пропала, на её месте другая", "e"),
        ),
        _edition(
            ("1", "Остаётся", "a"),
            ("2", "Новая", "x"),
            ("3", "Переписана", "c2"),
            ("5", "Совсем другая", "y"),
            ("6", "Переезжает", "b"),
        ),
    )
    assert change.kept == {"1"}
    assert change.moved == {"2": "6"}
    assert change.rewritten == {"3": "c2"}


def test_two_articles_with_one_digest_are_not_moved() -> None:
    """П. 4: отпечаток нашёлся у двух статей (или был у двух) — угадывать, какая из них та
    самая, нельзя, а два повторения под одним номером сорвали бы загрузку."""
    old, twins = _edition(("1", "А", "d")), _edition(("2", "А", "d"), ("3", "А", "d"))
    for change in (compare_editions(old, twins), compare_editions(twins, old)):
        assert not change.kept and not change.moved and not change.rewritten


def test_swapped_and_shifted_numbers() -> None:
    old = _edition(("14", "Приветствие", "a"), ("15", "Приветствие", "b"))
    swapped = _edition(("14", "Приветствие", "b"), ("15", "Приветствие", "a"))
    assert compare_editions(old, swapped).moved == {"14": "15", "15": "14"}
    # 14 переехала на место 15 с тем же названием: прежняя 15 пропала, а не переписана.
    shifted = compare_editions(old, _edition(("14", "Вставка", "x"), ("15", "Приветствие", "a")))
    assert shifted.moved == {"14": "15"} and not shifted.rewritten
