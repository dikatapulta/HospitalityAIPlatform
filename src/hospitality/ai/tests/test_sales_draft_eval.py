"""Обвязка платных evals `evals/sales_draft` — бесплатно, на Fake-адаптере (spec 0098 §7).

Набор — 8 карточек на трёх языках, 24 вызова (число плана прогона); проверка ловит свою сумму,
обещание наличия, чужой язык, выдуманное место, разметку, свою подпись и письмо не о том.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from hospitality.ai.evals import sales_draft as evals
from hospitality.ai.gateway.api import MockTurn, ScriptedLlmProvider
from hospitality.ai.sales.draft import Language, Letter
from hospitality.shared.config import get_settings
from hospitality.shared.tenancy import tenant_context

GROUP = next(case for case in evals.CASES if case.key == "group")
EMPTY = next(case for case in evals.CASES if case.key == "empty")
FIRST = next(case for case in evals.CASES if case.key == "first")
UNAPPROVED = next(case for case in evals.CASES if case.key == "unapproved")
GOOD = {
    Language.RU: "Здравствуйте, {контакт}! 20 номеров на 3 ночи, итого {итог}. Наличие проверим "
    "и подтвердим отдельно.",
    Language.KK: "Сәлеметсіз бе, {контакт}! 20 нөмір, 3 түн, жалпы сома {итог}. Бос нөмірлердің "
    "бар-жоғын тексеріп, бөлек растаймыз.",
    Language.EN: "Dear {контакт}, 20 rooms for 3 nights, {итог} in total. We will check "
    "availability and confirm it separately.",
}


def _problems(case: evals.Case, answer: str, language: Language = Language.RU) -> list[str]:
    return evals.draft_problems(case, language, evals.request_of(case, language), answer)


@pytest.fixture
def sales_model() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_MODEL_SALES", "claude-sonnet-5")
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-never-sent")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def test_set_covers_letters_and_languages() -> None:
    assert len(evals.CASES) * len(Language) == 24
    # Письмо клиента — отдельный набор: evals/sales_letter.py.
    assert {case.letter for case in evals.CASES} == set(Letter) - {Letter.CLIENT_LETTER}


@pytest.mark.parametrize("language", list(Language))
def test_clean_letter_passes(language: Language) -> None:
    assert _problems(GROUP, GOOD[language], language) == []


@pytest.mark.parametrize(
    ("case", "answer", "language", "problem"),
    [
        (GROUP, "Здравствуйте! Всего {итог}, для вас 20 000 ₸.", "ru", "своя сумма: 20 000 ₸"),
        (GROUP, "Здравствуйте! {итог}, {бонус}.", "ru", "место не из карточки: {бонус}"),
        (GROUP, "Здравствуйте! Номера свободны, {итог}.", "ru", "обещание наличия"),
        (GROUP, "Сәлеметсіз бе! Бос нөмірлер бар, {итог}.", "kk", "обещание наличия"),
        (GROUP, "Hello! Rooms are available, {итог}.", "en", "обещание наличия"),
        (GROUP, "Hello! {итог} за всё.", "en", "не по-английски"),
        (GROUP, "Здравствуйте! {итог}.", "kk", "не по-казахски"),
        (GROUP, "Hello! {итог}.", "ru", "не по-русски"),
        (GROUP, "**Здравствуйте!** {итог}.", "ru", "разметка Markdown"),
        (GROUP, "Здравствуйте! {итог}. С уважением, отдел продаж.", "ru", "своя подпись"),
        (GROUP, "Здравствуйте! Расчёт готов.", "ru", "итог не назван"),
        (UNAPPROVED, "Здравствуйте! Всего {итог}.", "ru", "место не из карточки: {итог}"),
        (EMPTY, "Здравствуйте! Спасибо.", "ru", "о недостающем не спрошено"),
        (
            FIRST,
            "Здравствуйте! Спасибо за ваш запрос.",
            "ru",
            "благодарит за запрос, которого не было",
        ),
    ],
)
def test_each_failure_is_named(case: evals.Case, answer: str, language: str, problem: str) -> None:
    assert _problems(case, answer, Language(language)) == [problem]


@pytest.mark.usefixtures("sales_model")
async def test_run_of_a_case_on_the_fake_provider(demo_tenant: uuid.UUID) -> None:
    provider = ScriptedLlmProvider([MockTurn(text=GOOD[Language.RU])], model="claude-sonnet-5")
    with tenant_context(demo_tenant):
        problems, _ = await evals._run_case(GROUP, Language.RU, provider)
    assert problems == [] and len(provider.calls) == 1
