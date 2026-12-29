"""Назначение `sales` — умения модели в «Продажах» (ADR-030, spec 0098 §7; #1517).

Свой кошелёк: исчерпанный бюджет продаж не трогает гостя, и наоборот; пустая модель —
ERR-AI-006 до провайдера; процесс не стартует с моделью вне прайс-листа или без ключа
её провайдера.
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

SALES_MODEL = "claude-sonnet-5"


def _request(purpose: LlmPurpose, text: str) -> LlmRequest:
    return LlmRequest(messages=[LlmMessage(role="user", content=text)], purpose=purpose)


SALES_REQUEST = _request("sales", "<card>\nВид запроса: группа\n</card>")
GUEST_REQUEST = _request("guest", "Привет!")


@pytest.fixture
def sales_enabled() -> Iterator[None]:
    """Назначение `sales` включено, ключ задан (свой `MonkeyPatch.context()` — как у
    фикстуры `memos_enabled` в `test_purpose_memos.py`)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_MODEL", "claude-sonnet-5")
        patch.setenv("LLM_MODEL_SALES", SALES_MODEL)
        patch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        patch.setenv("LLM_MODEL_MENTOR", "")
        patch.setenv("LLM_MODEL_IDEAS", "")
        patch.setenv("LLM_MODEL_MEMOS", "")
        patch.setenv("LLM_MODEL_STAFF_HELP", "")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _rows(tenant_id: uuid.UUID) -> list[LlmCallLog]:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return list(await session.scalars(select(LlmCallLog).order_by(LlmCallLog.created_at)))


def test_sales_budget_default_is_one_dollar(monkeypatch: pytest.MonkeyPatch) -> None:
    """Потолок spec 0098 §7 — $1 в день; модель — из `LLM_MODEL_SALES`."""
    monkeypatch.setenv("LLM_MODEL_SALES", SALES_MODEL)
    monkeypatch.delenv("LLM_SALES_DAILY_BUDGET_USD", raising=False)
    get_settings.cache_clear()
    try:
        config = purpose_settings("sales", get_settings())
    finally:
        get_settings.cache_clear()
    assert (config.model, config.daily_budget_usd) == (SALES_MODEL, Decimal("1.0"))


@pytest.mark.usefixtures("canonical_database", "sales_enabled")
async def test_spent_sales_budget_does_not_touch_guest(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Черновики съели свой потолок — гость отвечает."""
    tenant_a, _ = two_tenants
    monkeypatch.setenv("LLM_SALES_DAILY_BUDGET_USD", "1")
    monkeypatch.setenv("LLM_TENANT_DAILY_BUDGET_USD", "1")
    get_settings.cache_clear()
    expensive = MockLlmProvider(input_tokens=200_000, output_tokens=40_000)

    with tenant_context(tenant_a):
        await complete(SALES_REQUEST, provider=expensive)
        with pytest.raises(AppError) as error:
            await complete(SALES_REQUEST, provider=MockLlmProvider(model=SALES_MODEL))
        assert error.value.code == ERR_AI_BUDGET_EXCEEDED
        guest = await complete(GUEST_REQUEST, provider=MockLlmProvider())
    assert guest.text == "mock response"

    statuses = [(row.purpose, row.status) for row in await _rows(tenant_a)]
    assert statuses == [
        ("sales", LlmCallStatus.OK),
        ("sales", LlmCallStatus.BUDGET_EXCEEDED),
        ("guest", LlmCallStatus.OK),
    ]


@pytest.mark.usefixtures("canonical_database", "sales_enabled")
async def test_spent_guest_budget_does_not_stop_sales(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_a, _ = two_tenants
    monkeypatch.setenv("LLM_TENANT_DAILY_BUDGET_USD", "1")
    get_settings.cache_clear()

    with tenant_context(tenant_a):
        await complete(GUEST_REQUEST, provider=MockLlmProvider(input_tokens=400_000))  # $2
        with pytest.raises(AppError):
            await complete(GUEST_REQUEST, provider=MockLlmProvider())
        draft = await complete(SALES_REQUEST, provider=MockLlmProvider(model=SALES_MODEL))
    assert draft.text == "mock response"


@pytest.mark.usefixtures("canonical_database")
async def test_disabled_sales_purpose_is_refused_before_provider_and_log(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_a, _ = two_tenants
    monkeypatch.setenv("LLM_MODEL_SALES", "")
    get_settings.cache_clear()
    provider = MockLlmProvider()

    with tenant_context(tenant_a), pytest.raises(AppError) as error:
        await complete(SALES_REQUEST, provider=provider)

    assert error.value.code == ERR_AI_PURPOSE_NOT_CONFIGURED
    assert provider.calls == []
    assert await _rows(tenant_a) == []


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"LLM_MODEL_SALES": "claude-sonnet-5-20260101"}, "LLM_MODEL_SALES"),
        ({"ANTHROPIC_API_KEY": ""}, "LLM_MODEL_SALES"),
    ],
)
def test_startup_rejects_unusable_sales_configuration(
    sales_enabled: None, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str
) -> None:
    """Fail-fast старта (ADR-024 §2): модель в прайс-листе и ключ её провайдера."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()

    with pytest.raises(SystemExit) as error:
        validate_configured_model()
    assert expected in str(error.value)


def test_startup_passes_with_usable_sales_configuration(sales_enabled: None) -> None:
    validate_configured_model()  # не бросает — иначе тест упал бы здесь
