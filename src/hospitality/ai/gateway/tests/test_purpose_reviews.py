"""Назначение `reviews` — черновик ответа на отзыв с площадки (spec 0111 §4, #1658).

Свой кошелёк у каждого отеля: исчерпанный бюджет ответов не трогает ни гостя, ни другой отель;
пустая модель — ERR-AI-006 до провайдера; процесс не стартует с моделью вне прайс-листа или
без ключа её провайдера.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal

import pytest
from sqlalchemy import select

from hospitality.ai.gateway.api import (
    ERR_AI_BUDGET_EXCEEDED,
    ERR_AI_PURPOSE_NOT_CONFIGURED,
    LlmMessage,
    LlmPurpose,
    LlmRequest,
    MockLlmProvider,
    complete,
    validate_configured_model,
)
from hospitality.ai.gateway.models import LlmCallLog, LlmCallStatus
from hospitality.ai.gateway.purposes import purpose_settings
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

REVIEWS_MODEL = "claude-sonnet-5"


def _request(purpose: LlmPurpose, text: str) -> LlmRequest:
    return LlmRequest(messages=[LlmMessage(role="user", content=text)], purpose=purpose)


REVIEWS_REQUEST = _request("reviews", "<review>\nШумный кондиционер\n</review>")
GUEST_REQUEST = _request("guest", "Привет!")


@pytest.fixture
def reviews_enabled() -> Iterator[None]:
    """Назначение `reviews` включено, ключ задан (свой `MonkeyPatch.context()` — как у
    фикстуры `ideas_enabled` в `test_purpose_ideas.py`)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_MODEL", "claude-sonnet-5")
        patch.setenv("LLM_MODEL_REVIEWS", REVIEWS_MODEL)
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        patch.setenv("LLM_MODEL_MENTOR", "")
        patch.setenv("LLM_MODEL_IDEAS", "")
        patch.setenv("LLM_MODEL_MEMOS", "")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _rows(tenant_id: uuid.UUID) -> list[LlmCallLog]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return list(await session.scalars(select(LlmCallLog).order_by(LlmCallLog.created_at)))


def test_reviews_budget_default_is_one_dollar(monkeypatch: pytest.MonkeyPatch) -> None:
    """Потолок spec 0111 §4 — $1 в день; модель — из `LLM_MODEL_REVIEWS`."""
    monkeypatch.setenv("LLM_MODEL_REVIEWS", REVIEWS_MODEL)
    monkeypatch.delenv("LLM_REVIEWS_DAILY_BUDGET_USD", raising=False)
    get_settings.cache_clear()
    try:
        config = purpose_settings("reviews", get_settings())
    finally:
        get_settings.cache_clear()
    assert (config.model, config.daily_budget_usd) == (REVIEWS_MODEL, Decimal("1.0"))


@pytest.mark.usefixtures("canonical_database", "reviews_enabled")
async def test_spent_reviews_budget_does_not_touch_guest(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ответы съели свой потолок — гость отвечает, а у соседнего отеля потолок свой (P-4)."""
    tenant_a, tenant_b = two_tenants
    monkeypatch.setenv("LLM_REVIEWS_DAILY_BUDGET_USD", "1")
    monkeypatch.setenv("LLM_TENANT_DAILY_BUDGET_USD", "1")
    get_settings.cache_clear()
    expensive = MockLlmProvider(input_tokens=200_000, output_tokens=40_000)

    with tenant_context(tenant_a):
        await complete(REVIEWS_REQUEST, provider=expensive)
        with pytest.raises(AppError) as error:
            await complete(REVIEWS_REQUEST, provider=MockLlmProvider(model=REVIEWS_MODEL))
        assert error.value.code == ERR_AI_BUDGET_EXCEEDED
        guest = await complete(GUEST_REQUEST, provider=MockLlmProvider())
    assert guest.text == "mock response"
    with tenant_context(tenant_b):
        neighbour = await complete(REVIEWS_REQUEST, provider=MockLlmProvider(model=REVIEWS_MODEL))
    assert neighbour.text == "mock response"

    statuses = [(row.purpose, row.status) for row in await _rows(tenant_a)]
    assert statuses == [
        ("reviews", LlmCallStatus.OK),
        ("reviews", LlmCallStatus.BUDGET_EXCEEDED),
        ("guest", LlmCallStatus.OK),
    ]


@pytest.mark.usefixtures("canonical_database")
async def test_disabled_reviews_purpose_is_refused_before_provider_and_log(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_a, _ = two_tenants
    monkeypatch.setenv("LLM_MODEL_REVIEWS", "")
    get_settings.cache_clear()
    provider = MockLlmProvider()

    with tenant_context(tenant_a), pytest.raises(AppError) as error:
        await complete(REVIEWS_REQUEST, provider=provider)

    assert error.value.code == ERR_AI_PURPOSE_NOT_CONFIGURED
    assert provider.calls == []
    assert await _rows(tenant_a) == []


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"LLM_MODEL_REVIEWS": "claude-sonnet-5-20260101"}, "LLM_MODEL_REVIEWS"),
        ({"ANTHROPIC_API_KEY": ""}, "LLM_MODEL_REVIEWS"),
    ],
)
def test_startup_rejects_unusable_reviews_configuration(
    reviews_enabled: None, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str
) -> None:
    """Fail-fast старта (spec 0111 §4): модель в прайс-листе и ключ её провайдера."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()

    with pytest.raises(SystemExit) as error:
        validate_configured_model()
    assert expected in str(error.value)


def test_startup_passes_with_usable_reviews_configuration(reviews_enabled: None) -> None:
    validate_configured_model()  # не бросает — иначе тест упал бы здесь
