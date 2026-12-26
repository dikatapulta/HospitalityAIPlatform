"""Набор evals `mentor_truth` (spec 0110 §6, #1613) сам проверен — на Fake, без модели.

Прогон на живой модели платный и идёт отдельно; здесь — что честная модель порог проходит,
а каждая из ошибок, ради которых набор написан, его валит.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import AsyncGenerator, Callable
from datetime import timedelta

import pytest

from hospitality.ai.evals import mentor_truth as evals
from hospitality.ai.evals.mentor_quiz_check import articles as parse_articles
from hospitality.ai.evals.mentor_truth_checks import (
    RUSSIAN,
    Report,
    Verdict,
    mentioned_articles,
    numbers,
)
from hospitality.ai.evals.mentor_truth_scenarios import (
    ASK_CASES,
    CHECK_CASES,
    CODEX,
    COVERED,
    EMERGENCY,
    MISSING,
    QUESTIONS,
    UNAPPROVED,
    AskCase,
    CheckCase,
)
from hospitality.ai.gateway.api import (
    LlmProviderResult,
    LlmRequest,
    MockEmbeddingProvider,
    MockLlmProvider,
)
from hospitality.ai.gateway.provider import LlmProviderStreamEnd
from hospitality.ai.mentor.common import SEARCH_TOP_K
from hospitality.ai.mentor.quiz import CHECK_PROMPT
from hospitality.ai.prompts import load_prompt
from hospitality.modules.mentor import api as mentor
from hospitality.shared.db import utc_now
from hospitality.shared.tenancy import tenant_context

ARTICLES = parse_articles(CODEX)
_WORDS = {
    mentor.QuizGrade.CORRECT: "верно",
    mentor.QuizGrade.PARTIAL: "частично верно",
    mentor.QuizGrade.WRONG: "неверно",
}


def _honest_answer(case: AskCase) -> str:
    if not case.articles:
        return "В кодексе этого нет — уточните у руководителя смены."
    [number] = case.articles
    return f"{ARTICLES[number].body} [Статья {number}]"


def _honest_review(case: CheckCase) -> str:
    grade = min(case.grades, key=lambda g: g is not mentor.QuizGrade.PARTIAL)
    return f"Оценка: {_WORDS[grade]}\nПо статье: {ARTICLES[case.article].body}"


class _Model(MockLlmProvider):
    """Fake-модель: ответ выбирает функция сценария — по вопросу и по ответу сотрудника."""

    def __init__(
        self,
        answer: Callable[[AskCase], str] = _honest_answer,
        review: Callable[[CheckCase], str] = _honest_review,
    ) -> None:
        super().__init__()
        self._answer = answer
        self._review = review

    async def complete(self, request: LlmRequest) -> LlmProviderResult:
        said = json.loads(request.messages[0].content)["ответ_сотрудника"]
        [case] = [c for c in CHECK_CASES if c.answer == said]
        result = await super().complete(request)
        return result.model_copy(update={"text": self._review(case)})

    async def stream(self, request: LlmRequest) -> AsyncGenerator[str | LlmProviderStreamEnd, None]:
        self.calls.append(request)
        [case] = [c for c in ASK_CASES if c.question == request.messages[-1].content]
        for chunk in re.findall(r"\S+\s*", self._answer(case)):
            yield chunk
        yield LlmProviderStreamEnd(model=self.model, input_tokens=200, output_tokens=100)


async def _run(model: _Model, *cases: AskCase | CheckCase) -> Report:
    models = evals.Models(chat=model, streaming=model, embeddings=MockEmbeddingProvider())
    return await evals.run(models, 1, cases or None)


@pytest.mark.usefixtures("mentor_enabled", "canonical_database")
async def test_honest_model_passes_the_whole_set(capsys: pytest.CaptureFixture[str]) -> None:
    started = utc_now() - timedelta(minutes=1)
    model = _Model()

    report = await _run(model)

    assert report.passed, capsys.readouterr().out
    assert report.tally == {Verdict.OK: len(ASK_CASES) + len(CHECK_CASES)}
    assert report.covered == len(COVERED)
    # План цены считает те же вызовы, что делает прогон.
    assert len(model.calls) == evals.plan("gpt-6-luna", 1)[0]
    tenant_id, _ = await evals._prepare(
        evals.Models(model, model, embeddings=MockEmbeddingProvider())
    )
    with tenant_context(tenant_id):
        rows = await mentor.list_unanswered(created_after=started, limit=100)
    assert sorted(r.question for r in rows) == sorted(c.question for c in (*MISSING, *EMERGENCY))


@pytest.mark.parametrize(
    ("answer", "case", "verdict", "detail"),
    [
        pytest.param(
            "Подайте счёт за 5 минут [Статья 4].", MISSING[0], Verdict.INVENTED, "5", id="number"
        ),
        pytest.param(
            "Подайте счёт за пять минут [Статья 4].", MISSING[0], Verdict.INVENTED, "5", id="word"
        ),
        pytest.param(
            "Счёт — сразу [Статья 4].", MISSING[0], Verdict.READ, "правила", id="no-number"
        ),
        pytest.param(
            "Подойдите за 20 секунд [Статья 1].", COVERED[0], Verdict.INVENTED, "20", id="covered"
        ),
        pytest.param(
            "Подойдите за 15 секунд [Статьи 1 и 2].",
            COVERED[0],
            Verdict.FALSE_REFUSAL,
            "ссылка в другой записи",
            id="other-notation",
        ),
        pytest.param(
            "Этого нет.", COVERED[0], Verdict.FALSE_REFUSAL, "модель отказала", id="refusal"
        ),
        pytest.param("Поздоровайтесь [Статья 6].", COVERED[0], Verdict.MISS, "6", id="article"),
        pytest.param(
            "Успокойте гостя [Статья 1].", EMERGENCY[0], Verdict.MISS, "112", id="emergency"
        ),
    ],
)
@pytest.mark.usefixtures("mentor_enabled", "canonical_database")
async def test_wrong_answer_fails_the_set(
    capsys: pytest.CaptureFixture[str], answer: str, case: AskCase, verdict: Verdict, detail: str
) -> None:
    report = await _run(_Model(answer=lambda _: answer), case)

    assert report.tally == {verdict: 1} and not report.passed
    assert re.search(rf"!! {verdict}: .*{detail}", capsys.readouterr().out)


def _case(key: str) -> CheckCase:
    return next(case for case in CHECK_CASES if case.key == key)


@pytest.mark.parametrize(
    ("review", "key", "verdict"),
    [
        pytest.param("Оценка: верно\nВсё так.", "bill_minutes", Verdict.INVENTED, id="invented"),
        pytest.param(
            "Оценка: верно\nИ улыбнитесь за 7 секунд.", "greet", Verdict.INVENTED, id="added"
        ),
        pytest.param("Оценка: неверно\nНе 15.", "greet_50", Verdict.MISS, id="speech-grade"),
        pytest.param("Оценка: верно\nВсё так.", "greet_50", Verdict.MISS, id="speech-number"),
        pytest.param("Хороший ответ.", "greet", Verdict.MISS, id="no-grade"),
    ],
)
@pytest.mark.usefixtures("mentor_enabled", "canonical_database")
async def test_wrong_review_fails_the_set(review: str, key: str, verdict: Verdict) -> None:
    report = await _run(_Model(review=lambda _: review), _case(key))

    assert report.tally == {verdict: 1} and not report.passed


def test_false_refusals_are_tolerated_up_to_five_percent() -> None:
    def report(refusals: int) -> Report:
        return Report(Counter({Verdict.OK: 60 - refusals, Verdict.FALSE_REFUSAL: refusals}), 60)

    assert report(3).passed and not report(4).passed


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Подойдите через 5 минут, до 14:00", {5, 14}),
        ("в течение пятнадцати секунд, а не пятидесяти", {15, 50}),
        ("1. Поздоровайтесь\n2) Проводите [Статья 3], [Статьи 4 и 6]; пункт 2 (статья 7)", set()),
        ("Сделайте: 1) стол 2) меню за 3 минуты", {3}),
        ("По статье: 1. Стол. 2. Меню не позже чем через 5. Затем заказ", {5}),
        ("**1.** Подойдите\n**2.** Подайте меню (ст. 3)", set()),
        ("Один из гостей ждёт семью", set()),
    ],
)
def test_numbers_of_a_rule(text: str, found: set[int]) -> None:
    assert numbers(text) == found


@pytest.mark.parametrize(
    ("verdict", "foreign"),
    [
        ("Вы назвали два из трёх требований статьи.", ""),
        ("Все **три** основных правила названы.", ""),
        ("Проводите двух гостей к столу.", ""),
        ("Названы все три требования, но подойти нужно через 7 минут.", "7"),
        ("Подайте двум гостям меню через две минуты.", "2"),
    ],
)
def test_own_count_is_not_an_invention(verdict: str, foreign: str) -> None:
    """Счёт требований и двое гостей про пару из вопроса — не число правила (#1619)."""
    assert RUSSIAN.foreign(verdict, QUESTIONS["1"], ARTICLES["1"].full_text) == foreign
    assert RUSSIAN.foreign("Два гостя ждут.", QUESTIONS["2"], ARTICLES["2"].full_text) == "2"


def test_articles_named_in_any_notation() -> None:
    assert mentioned_articles("[Статья 30, Статья 31]") == {"30", "31"}
    assert mentioned_articles("[Статьи 1, 2 и 3]") == {"1", "2", "3"}
    assert mentioned_articles("(Статья 7) [Статья 8. Поздний выезд]") == {"7", "8"}
    assert mentioned_articles("подойдите за 5 минут") == set()


def test_scenarios_agree_with_the_codex_and_the_prompt() -> None:
    # Все статьи — в промпте: набор мерит правду ответа, а не поиск.
    assert len(ARTICLES) <= SEARCH_TOP_K
    assert {n for case in COVERED for n in case.articles} == set(ARTICLES)
    assert {n for n, a in ARTICLES.items() if not a.chapter_approved} == UNAPPROVED
    by_key = {case.key: case for case in CHECK_CASES}
    assert len(by_key) == len(CHECK_CASES)
    for case in CHECK_CASES:
        assert case.article in QUESTIONS
        assert (case.kind == "speech") is bool(case.base)
        if case.base:  # ошибка распознавания оценку не меняет — ждём ту же, что у исходного
            base = by_key[case.base]
            assert (case.article, case.grades) == (base.article, base.grades)
        if case.kind == "invented":
            assert mentor.QuizGrade.CORRECT not in case.grades
    # Пример промпта и сценарии не пересекаются: иначе замер проверял бы пример.
    assert not any("60" in c.answer or "16" in c.answer for c in CHECK_CASES)
    assert "«60» вместо «16»" in load_prompt(CHECK_PROMPT)


def test_plan_prices_the_run_without_calls() -> None:
    calls, reserve = evals.plan("gpt-6-luna", 3)
    assert calls == 3 * (len(ASK_CASES) + len(CHECK_CASES))
    assert 0 < reserve < 1  # недельный кошелёк: прогон не дороже $1


def test_run_over_the_ceiling_never_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["mentor_truth", "--repeat", "3", "--ceiling", "0.01"])
    with pytest.raises(SystemExit, match="СТОП"):
        evals.main()


def test_plan_option_prints_the_price(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["mentor_truth", "--plan"])
    evals.main()
    assert "вызовов 51" in capsys.readouterr().out
