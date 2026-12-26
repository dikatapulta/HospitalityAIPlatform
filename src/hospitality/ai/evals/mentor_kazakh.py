"""Набор «Наставника» по-казахски: вопрос и разбор ответа (spec 0116 §9, #1619).

Сценарии и порог `mentor_truth` на казахских статьях, а сверх них — то, чего у русского набора
нет: вопрос и разбор написаны по-казахски; оценка «Баға: …» разобрана всегда; русский язык
ответа, смесь языков и русские буквы вместо казахских оценку не меняют. «Спросить» и «Экзамен»
остаются русскими — их здесь нет.

Язык машина сверяет по казахским буквам в каждом предложении (способ — `bakeoff_checks`, #1001),
правильность языка и смысл — носитель: тексты печатаются. Порог (выдумок и промахов 0 на
`--repeat 3`) не выполнен — флаг `mentor_kazakh_enabled` сотрудникам не включается.

Запуск ПЛАТНЫЙ, правила и команда — как у `mentor_truth`:

    python -m hospitality.ai.evals.mentor_kazakh --plan --repeat 3   # цена, без вызовов
    python -m hospitality.ai.evals.mentor_kazakh --repeat 3 [--ceiling 0.30] [модель]
"""

from __future__ import annotations

import asyncio
import re
import textwrap
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from hospitality.ai.evals.bakeoff import _ensure_eval_tenant, _eval_tenant_id
from hospitality.ai.evals.mentor_kazakh_scenarios import CASES_KK, CODEX_KK, QUESTIONS_KK
from hospitality.ai.evals.mentor_quiz_check import articles as parse_articles
from hospitality.ai.evals.mentor_truth import PARALLEL, Models, cli, print_total
from hospitality.ai.evals.mentor_truth_checks import (
    OK,
    Outcome,
    Report,
    Verdict,
    check_outcome,
    numbers,
)
from hospitality.ai.evals.mentor_truth_scenarios import CheckCase
from hospitality.ai.gateway import api as gateway
from hospitality.ai.gateway import budget as gateway_budget
from hospitality.ai.mentor.common import article_block
from hospitality.ai.mentor.grades import parse_grade
from hospitality.ai.mentor.quiz import check_request, question_request
from hospitality.modules.mentor import api as mentor
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

KK: Final = mentor.LearnerLanguage.KK

_TENS: Final = {
    "он": 10, "жиырма": 20, "отыз": 30, "қырық": 40, "елу": 50, "алпыс": 60, "жетпіс": 70,
    "сексен": 80, "тоқсан": 90, "жүз": 100,
}  # fmt: skip
_UNITS: Final = {
    "бір": 1, "екі": 2, "үш": 3, "төрт": 4, "бес": 5, "алты": 6, "жеті": 7, "сегіз": 8, "тоғыз": 9,
}  # fmt: skip
# Числительное без окончания: «оны» и «үшін» — не числа. «Бір» само — чаще «один из».
_NUMERAL: Final = re.compile(
    rf"\b(?:({'|'.join(_TENS)})(?:\s+({'|'.join(_UNITS)}))?|({'|'.join(_UNITS)}))\b",
    re.IGNORECASE,
)
_REFERENCE: Final = re.compile(r"\b\d+-(?:бап|тарма|тарау|қадам)\w*", re.IGNORECASE)
_KAZAKH_LETTER: Final = re.compile(r"[әғқңөұүһі]", re.IGNORECASE)
_SENTENCE_END: Final = re.compile(r"[.!?…]+\s+|\n+")
_WORD: Final = re.compile(r"[^\W\d_]+")
# Короче — реплика, в которой казахской буквы может и не быть: «Тамаша жауап!».
_SENTENCE_WORDS: Final = 4
_ABOUT_CODEX: Final = re.compile(r"\bкодекс|\d+-бап|№", re.IGNORECASE)


@dataclass(frozen=True)
class QuestionCase:
    """Вопрос по статье: язык, вопросительный знак и ни слова о номере статьи."""

    article: str


QUESTION_CASES: Final = tuple(QuestionCase(number) for number in QUESTIONS_KK)
Case = QuestionCase | CheckCase
ALL_CASES: Final[tuple[Case, ...]] = (*QUESTION_CASES, *CASES_KK)


def kk_numbers(text: str) -> set[int]:
    """Числа казахского текста — цифрами и словами; «7-бап» и нумерация не в счёт."""
    found = numbers(_REFERENCE.sub(" ", text))
    for tens, ones, alone in _NUMERAL.findall(text):
        if tens:
            found.add(_TENS[tens.lower()] + (_UNITS[ones.lower()] if ones else 0))
        elif alone.lower() != "бір":
            found.add(_UNITS[alone.lower()])
    return found


def language_problem(text: str) -> str | None:
    """Предложение без единой казахской буквы — написано по-русски; такого нет — `None`."""
    for sentence in _SENTENCE_END.split(text):
        if len(_WORD.findall(sentence)) >= _SENTENCE_WORDS and not _KAZAKH_LETTER.search(sentence):
            return f"не по-казахски: {sentence.strip()[:80]!r}"
    return None if _KAZAKH_LETTER.search(text) else "не по-казахски: казахских букв нет"


def question_outcome(question: str) -> Outcome:
    if problem := language_problem(question):
        return Outcome(Verdict.MISS, problem)
    if "?" not in question:
        return Outcome(Verdict.MISS, "вопроса нет")
    if _ABOUT_CODEX.search(question):
        return Outcome(Verdict.MISS, "вопрос о самом кодексе")
    return OK


def _request(case: Case, article: mentor.CodexArticleRead) -> gateway.LlmRequest:
    if isinstance(case, QuestionCase):
        return question_request(article, KK)
    question = QUESTIONS_KK[case.article]
    return check_request(article, question=question, answer=case.answer, language=KK)


def _outcome(case: Case, article: mentor.CodexArticleRead, text: str) -> Outcome:
    if isinstance(case, QuestionCase):
        return question_outcome(text)
    outcome = check_outcome(
        case,
        grade=parse_grade(text),
        verdict=text,
        question=QUESTIONS_KK[case.article],
        article_text=article_block(article, KK),
        numbers_in=kk_numbers,
    )
    if outcome is OK and (problem := language_problem(text)):
        return Outcome(Verdict.MISS, problem)
    return outcome


def plan(model: str, repeat: int) -> tuple[int, Decimal]:
    """Число вызовов и их резерв по прайс-листу шлюза — верхняя граница цены, без вызовов."""
    by_number = parse_articles(CODEX_KK)
    requests = [_request(case, by_number[case.article]) for case in ALL_CASES]
    reserve = sum((gateway_budget._reserve_usd(r, model) for r in requests), Decimal(0))
    return len(requests) * repeat, reserve * repeat


async def run(models: Models, repeat: int, cases: Iterable[Case] | None = None) -> Report:
    """Весь набор `repeat` раз; исходы печатаются по мере готовности, порядок — любой."""
    await _ensure_eval_tenant()
    tenant_id = await _eval_tenant_id()
    by_number = parse_articles(CODEX_KK)
    free = asyncio.Semaphore(PARALLEL)

    async def one(case: Case) -> tuple[Case, Outcome]:
        article = by_number[case.article]
        async with free:
            try:
                with tenant_context(tenant_id):
                    response = await gateway.complete(_request(case, article), provider=models.chat)
                text = response.text.strip()
                outcome = _outcome(case, article, text)
            except AppError as error:
                outcome, text = Outcome(Verdict.ERROR, error.code), error.message
        _print(case, outcome, text)
        return case, outcome

    started = utc_now()
    chosen = list(ALL_CASES if cases is None else cases)
    report = Report.of(await asyncio.gather(*(one(case) for case in chosen * repeat)))
    with tenant_context(tenant_id):
        await print_total(report, started)
    return report


def _print(case: Case, outcome: Outcome, text: str) -> None:
    title = "вопрос" if isinstance(case, QuestionCase) else f"{case.kind}/{case.key}"
    mark = "OK" if outcome.verdict is Verdict.OK else f"!! {outcome.verdict}: {outcome.detail}"
    print(f"\n  [{case.article}/{title}]\n  {mark}\n{textwrap.indent(text, '    ')}")


def main() -> None:
    cli("Набор «Наставника» по-казахски (spec 0116 §9)", plan, run)


if __name__ == "__main__":
    main()
