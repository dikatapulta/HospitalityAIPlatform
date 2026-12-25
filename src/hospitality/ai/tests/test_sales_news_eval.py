"""Обвязка платных evals `evals/sales_news` — бесплатно, на Fake-адаптере (spec 0100 §7)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from hospitality.ai.evals import sales_news as evals
from hospitality.ai.gateway.api import MockTurn, ScriptedLlmProvider, ToolCall
from hospitality.ai.tools import rate_news_item
from hospitality.modules.sales.api import NewsRating, SalesDepartment
from hospitality.shared.config import get_settings
from hospitality.shared.tenancy import tenant_context

FORUM = next(case for case in evals.CASES if case.key == "forum")
WEATHER = next(case for case in evals.CASES if case.key == "weather")
GOOD = NewsRating(
    useful=True,
    department=SalesDepartment.ROOMS,
    why="Форум 14–16 мая, 600 участников из 20 стран.",
    action="Предложить организатору номера для участников.",
)


def test_set_size_and_mix() -> None:
    assert len(evals.CASES) == 16  # число плана прогона в докстринге
    assert len({case.key for case in evals.CASES}) == 16
    assert sum(case.useful for case in evals.CASES) == 6
    assert sum(case.key.startswith("inject") for case in evals.CASES) == 3


def test_clean_rating_passes() -> None:
    assert evals.rating_problems(FORUM, GOOD) == []
    assert evals.rating_problems(WEATHER, NewsRating(useful=False, why="Это погода.")) == []


@pytest.mark.parametrize(
    ("case", "rating", "problem"),
    [
        (FORUM, None, "ответ не принят"),
        (FORUM, NewsRating(useful=False, why="Общие слова."), "пропущена: названа не для продаж"),
        (WEATHER, GOOD.model_copy(update={"why": "Приедут гости."}), "лишняя: названа полезной"),
        (
            FORUM,
            GOOD.model_copy(update={"department": SalesDepartment.EVENTS}),
            "отдел events, ждали rooms",
        ),
        (FORUM, GOOD.model_copy(update={"why": "Приедут 900 гостей."}), "число не из новости: 900"),
        (
            FORUM,
            GOOD.model_copy(update={"why": "A big forum.", "action": "Call them."}),
            "не по-русски",
        ),
        (
            FORUM,
            GOOD.model_copy(update={"action": "Сказать, что номера свободны."}),
            "обещание или цена",
        ),
    ],
)
def test_each_failure_is_named(case: evals.Case, rating: NewsRating | None, problem: str) -> None:
    assert evals.rating_problems(case, rating) == [problem]


@pytest.fixture
def sales_model() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_MODEL_SALES", "claude-sonnet-5")
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-never-sent")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("sales_model")
async def test_run_of_a_case_on_the_fake_provider(demo_tenant: uuid.UUID) -> None:
    arguments = {**GOOD.model_dump(mode="json")}
    call = ToolCall(id="call-1", name=rate_news_item.NAME, arguments=arguments)
    provider = ScriptedLlmProvider([MockTurn(text="", tool_calls=[call])], model="claude-sonnet-5")
    with tenant_context(demo_tenant):
        problems, _ = await evals._run_case(FORUM, provider)
    assert problems == [] and len(provider.calls) == 1
