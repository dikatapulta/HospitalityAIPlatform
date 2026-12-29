"""Оценка в начале проверки ответа — общий разбор «Тренировки», урока дня и экзамена.

Первая строка проверки — «Оценка: верно / частично верно / неверно», у казахской статьи —
«Баға: дұрыс / жартылай дұрыс / қате» (spec 0116 §5). Та же строка — у цветной метки в чате
(`static/mentor_chat.js`): считаем то, что увидел сотрудник.

По-русски варианты различаются первой буквой, по-казахски — нет: «дұрыс емес» — это «неверно»,
и модель вправе так написать, хотя промпт просит «қате». Поэтому казахская оценка принимается,
только когда строка кончилась: в потоке — переводом строки, точкой или «!», в целом ответе —
ещё и концом текста. Дальше идёт что-то иное («дұрыс жауап емес») — оценки нет.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Final

from hospitality.ai.gateway import api as gateway
from hospitality.ai.mentor.common import MentorDelta, require_text
from hospitality.modules.mentor import api as mentor
from hospitality.shared.metrics import record_mentor_turn_failure

# Звёздочки — модель иногда выделяет оценку жирным.
_GRADE = re.compile(r"^\s*\**Оценка:?\**\s*\**(частично верно|неверно|верно)", re.IGNORECASE)
_KK_GRADE = r"^\s*\**Баға:?\**\s*\**(жартылай дұрыс|дұрыс емес|дұрыс|қате)\**[ \t]*"
_KK_GRADE_IN_STREAM = re.compile(rf"{_KK_GRADE}(?=[.!\n])", re.IGNORECASE)
_KK_GRADE_IN_FULL = re.compile(rf"{_KK_GRADE}(?=[.!\n]|\Z)", re.IGNORECASE)
_KK_VERDICT = re.compile(r"^\s*\**Баға", re.IGNORECASE)
_RU_VERDICT = re.compile(r"^\s*\**Оценка", re.IGNORECASE)
_KK_LETTER = re.compile("[әғқңөұүһі]", re.IGNORECASE)
_GRADES: Final = {
    "верно": mentor.QuizGrade.CORRECT,
    "частично верно": mentor.QuizGrade.PARTIAL,
    "неверно": mentor.QuizGrade.WRONG,
    "дұрыс": mentor.QuizGrade.CORRECT,
    "жартылай дұрыс": mentor.QuizGrade.PARTIAL,
    "қате": mentor.QuizGrade.WRONG,
    "дұрыс емес": mentor.QuizGrade.WRONG,
}
# Столько знаков начала проверки без строки оценки — её там нет: сама строка короче
# («**Оценка:** частично верно» — 26 знаков), запас — на пробелы и разметку.
GRADE_LOOKAHEAD_CHARS: Final = 64


def parse_grade(verdict: str) -> mentor.QuizGrade | None:
    """«Оценка: частично верно…» → `PARTIAL`; оценки в начале текста нет — `None`."""
    match = _GRADE.match(verdict) or _KK_GRADE_IN_FULL.match(verdict)
    return _GRADES[match.group(1).lower()] if match else None


def verdict_language(verdict: str) -> mentor.LearnerLanguage:
    """Язык записанной проверки — по её первой строке: отдельно он не хранится. Строки оценки нет —
    по казахским буквам: иначе такую проверку прочёл бы вслух русский голос (spec 0116 §7)."""
    kazakh = _KK_VERDICT.match(verdict) or (
        not _RU_VERDICT.match(verdict) and _KK_LETTER.search(verdict)
    )
    return mentor.LearnerLanguage.KK if kazakh else mentor.LearnerLanguage.RU


async def read_grade(
    replies: AsyncIterator[MentorDelta | gateway.LlmResponse], *, flow: str
) -> tuple[str, mentor.QuizGrade | None, gateway.LlmResponse | None]:
    """Начало проверки, пока сотрудник его не видел: `(текст, оценка, ответ модели)`.

    Куски копятся, пока строка оценки не разобрана или пока не ясно, что её нет
    (`GRADE_LOOKAHEAD_CHARS` знаков без неё), либо пока поток не кончился — тогда
    третьим идёт ответ модели, а текст — весь ответ. Разобранная оценка дальше не
    меняется. Пустой ответ — ERR-AI-003 до записи. Оценки нет — отказ в счёт линии
    алертера ERR-OPS-021 (#1050): ответ не засчитан, а сотрудник этого не знает.
    """
    head = ""
    response: gateway.LlmResponse | None = None
    async for item in replies:
        if not isinstance(item, MentorDelta):
            response = item
            break
        head += item.text
        settled = _GRADE.match(head) or _KK_GRADE_IN_STREAM.match(head)
        if settled or len(head.lstrip()) >= GRADE_LOOKAHEAD_CHARS:
            return head, _graded(head, flow), None
    verdict = require_text(response, flow=flow)
    return verdict, _graded(verdict, flow), response


def _graded(verdict: str, flow: str) -> mentor.QuizGrade | None:
    grade = parse_grade(verdict)
    if grade is None:
        record_mentor_turn_failure(flow, "ungraded")
    return grade
