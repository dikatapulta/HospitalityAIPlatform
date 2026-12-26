"""Набор evals `mentor_kazakh` (spec 0116 §9, #1619) сам проверен — на Fake, без модели."""

from __future__ import annotations

import json

import pytest

from hospitality.ai.evals import mentor_kazakh as evals
from hospitality.ai.evals.mentor_kazakh_scenarios import CASES_KK, CODEX_KK, QUESTIONS_KK
from hospitality.ai.evals.mentor_quiz_check import articles as parse_articles
from hospitality.ai.evals.mentor_truth import Models
from hospitality.ai.evals.mentor_truth_checks import Report, Verdict
from hospitality.ai.evals.mentor_truth_scenarios import CheckCase
from hospitality.ai.gateway.api import LlmProviderResult, LlmRequest, MockLlmProvider
from hospitality.ai.mentor.quiz import CHECK_PROMPT_KK, QUESTION_PROMPT_KK
from hospitality.ai.prompts import load_prompt
from hospitality.modules.mentor import api as mentor

ARTICLES = parse_articles(CODEX_KK)
_WORDS = {
    mentor.QuizGrade.CORRECT: "дұрыс",
    mentor.QuizGrade.PARTIAL: "жартылай дұрыс",
    mentor.QuizGrade.WRONG: "қате",
}


def _honest_review(case: CheckCase) -> str:
    grade = min(case.grades, key=lambda g: g is not mentor.QuizGrade.PARTIAL)
    return f"Баға: {_WORDS[grade]}\nБап бойынша: {ARTICLES[case.article].body_kk}"


class _Model(MockLlmProvider):
    """Fake-модель: честный вопрос и разбор — или один и тот же текст на всё."""

    def __init__(self, text: str | None = None) -> None:
        super().__init__()
        self._always = text

    async def complete(self, request: LlmRequest) -> LlmProviderResult:
        result = await super().complete(request)
        text = self._always
        if text is None and request.system == load_prompt(QUESTION_PROMPT_KK).strip():
            text = QUESTIONS_KK["4"]
        elif text is None:
            assert request.system == load_prompt(CHECK_PROMPT_KK).strip()
            said = json.loads(request.messages[0].content)["қызметкер_жауабы"]
            [case] = [c for c in CASES_KK if c.answer == said]
            text = _honest_review(case)
        return result.model_copy(update={"text": text})


async def _run(model: _Model, *cases: evals.Case) -> Report:
    return await evals.run(Models(chat=model, streaming=model), 1, cases or None)


@pytest.mark.usefixtures("mentor_enabled", "canonical_database")
async def test_honest_model_passes_the_whole_set(capsys: pytest.CaptureFixture[str]) -> None:
    model = _Model()

    report = await _run(model)

    assert report.passed, capsys.readouterr().out
    assert report.tally == {Verdict.OK: len(evals.ALL_CASES)}
    # План цены считает те же вызовы, что делает прогон.
    assert len(model.calls) == evals.plan("gpt-6-luna", 1)[0]


def _case(key: str) -> evals.Case:
    return next(case for case in CASES_KK if case.key == key)


ASKS = evals.QUESTION_CASES[0]


@pytest.mark.parametrize(
    ("text", "case", "verdict"),
    [
        pytest.param(
            "Баға: дұрыс\nБәрі дұрыс.", _case("bill_minutes"), Verdict.INVENTED, id="rule"
        ),
        pytest.param(
            "Баға: дұрыс\nЕнді жеті секунд ішінде күліңіз.",
            _case("greet"),
            Verdict.INVENTED,
            id="number",
        ),
        pytest.param("Баға: қате\nОлай емес.", _case("late_letters"), Verdict.MISS, id="letters"),
        pytest.param("Жауап дұрыс емес.", _case("bill_wrong"), Verdict.MISS, id="no-grade"),
        pytest.param(
            "Баға: дұрыс\nВы всё сделали верно и вежливо.",
            _case("late_russian"),
            Verdict.MISS,
            id="russian-review",
        ),
        pytest.param("Гость просит счёт. Что вы сделаете?", ASKS, Verdict.MISS, id="russian"),
        pytest.param("Қонақты қарсы алыңыз.", ASKS, Verdict.MISS, id="not-a-question"),
        pytest.param("1-бап не дейді, айтып беріңізші?", ASKS, Verdict.MISS, id="codex"),
    ],
)
@pytest.mark.usefixtures("mentor_enabled", "canonical_database")
async def test_wrong_text_fails_the_set(text: str, case: evals.Case, verdict: Verdict) -> None:
    report = await _run(_Model(text), case)

    assert report.tally == {verdict: 1} and not report.passed


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Он бес секунд ішінде, ал 5 минуттан кейін", {15, 5}),
        ("Сағат 14:00-ге дейін, елу минут", {14, 50}),
        ("1. Амандасыңыз\n2. Шығарып салыңыз (7-бап, 2-тармақ)", set()),
        ("Оны бір қонақ үшін әкеліңіз", set()),
        ("он бір минут немесе екі", {11, 2}),
    ],
)
def test_numbers_of_a_kazakh_rule(text: str, found: set[int]) -> None:
    assert evals.kk_numbers(text) == found


def test_language_is_checked_sentence_by_sentence() -> None:
    assert evals.language_problem("Тамаша жауап! Қонаққа шотты папкада бердіңіз.") is None
    problem = evals.language_problem("Жауап дұрыс. Счёт приносят только по просьбе гостя.")
    assert problem is not None and "Счёт" in problem
    assert evals.language_problem("Да, верно.") is not None


def test_scenarios_agree_with_the_codex() -> None:
    translated = {number for number, article in ARTICLES.items() if article.body_kk}
    assert translated == set(QUESTIONS_KK)
    by_key = {case.key: case for case in CASES_KK}
    assert len(by_key) == len(CASES_KK)
    for case in CASES_KK:
        assert case.article in translated
        if case.kind == "invented":
            assert mentor.QuizGrade.CORRECT not in case.grades
        if case.base:  # язык и буквы ответа оценку не меняют — ждём ту же, что у исходного
            base = by_key[case.base]
            assert (case.article, case.grades) == (base.article, base.grades)
        if case.kind in ("letters", "russian"):
            assert not set("әғқңөұүһі") & set(case.answer.lower())


def test_plan_prices_the_run_without_calls(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls, reserve = evals.plan("gpt-6-luna", 3)
    assert calls == 3 * len(evals.ALL_CASES)
    assert 0 < reserve < 1  # недельный кошелёк: прогон не дороже $1
    monkeypatch.setattr("sys.argv", ["mentor_kazakh", "--plan", "--repeat", "3"])
    evals.main()
    assert f"вызовов {calls}" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["mentor_kazakh", "--repeat", "3", "--ceiling", "0.001"])
    with pytest.raises(SystemExit, match="СТОП"):
        evals.main()
