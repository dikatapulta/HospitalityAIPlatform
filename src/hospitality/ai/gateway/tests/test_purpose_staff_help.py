"""Назначение `staff_help` — помощник в кабинете персонала (spec 0094 §5, §10 PR 1).

Свой кошелёк: исчерпанный бюджет помощника не трогает гостя, и наоборот; пустая модель —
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

STAFF_HELP_MODEL = "claude-haiku-5-5"


def _request(purpose: LlmPurpose, text: str) -> LlmRequest:
    return LlmRequest(messages=[LlmMessage(role="user", content=text)], purpose=purpose)


HELP_REQUEST = _request("staff_help", "Где настроить подпись?")
GUEST_REQUEST = _request("guest", "Привет!")


@pytest.fixture
def staff_help_enabled() -> Iterator[None]:
    """Назначение `staff_help` включено, ключ задан (свой `MonkeyPatch.context()` — как у
    фикстуры `memos_enabled` в `test_purpose_memos.py`)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LLM_MODEL", "claude-sonnet-5")
        patch.setenv("LLM_MODEL_STAFF_HELP", STAFF_HELP_MODEL)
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


def test_staff_help_budget_default_is_three_dollars(monkeypatch: pytest.MonkeyPatch) -> None:
    """Потолок spec 0094 §5 — $3 в день на отель; модель — из `LLM_MODEL_STAFF_HELP`."""
    monkeypatch.setenv("LLM_MODEL_STAFF_HELP", STAFF_HELP_MODEL)
    monkeypatch.delenv("LLM_STAFF_HELP_DAILY_BUDGET_USD", raising=False)
    get_settings.cache_clear()
    try:
        config = purpose_settings("staff_help", get_settings())
    finally:
        get_settings.cache_clear()
    assert (config.model, config.daily_budget_usd) == (STAFF_HELP_MODEL, Decimal("3.0"))


@pytest.mark.usefixtures("canonical_database", "staff_help_enabled")
async def test_spent_staff_help_budget_does_not_touch_guest(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Помощник съел свой потолок — гость отвечает (§11 спеки).

    Длинный вызов Haiku 5.5 (200 тыс. входа, 40 тыс. выхода) стоит по цене длинного
    запроса: $0,10 + $0,10 = $0,2, а не $0,04 по короткой строке.
    """
    tenant_a, _ = two_tenants
    monkeypatch.setenv("LLM_STAFF_HELP_DAILY_BUDGET_USD", "0.1")
    monkeypatch.setenv("LLM_TENANT_DAILY_BUDGET_USD", "1")
    get_settings.cache_clear()
    expensive = MockLlmProvider(model=STAFF_HELP_MODEL, input_tokens=200_000, output_tokens=40_000)

    with tenant_context(tenant_a):
        await complete(HELP_REQUEST, provider=expensive)
        with pytest.raises(AppError) as error:
            await complete(HELP_REQUEST, provider=MockLlmProvider(model=STAFF_HELP_MODEL))
        assert error.value.code == ERR_AI_BUDGET_EXCEEDED
        guest = await complete(GUEST_REQUEST, provider=MockLlmProvider())
    assert guest.text == "mock response"

    rows = await _rows(tenant_a)
    assert [(row.purpose, row.status) for row in rows] == [
        ("staff_help", LlmCallStatus.OK),
        ("staff_help", LlmCallStatus.BUDGET_EXCEEDED),
        ("guest", LlmCallStatus.OK),
    ]
    assert rows[0].cost_usd == Decimal("0.2")


@pytest.mark.usefixtures("canonical_database")
async def test_disabled_staff_help_purpose_is_refused_before_provider_and_log(
    two_tenants: tuple[uuid.UUID, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_a, _ = two_tenants
    monkeypatch.setenv("LLM_MODEL_STAFF_HELP", "")
    get_settings.cache_clear()
    provider = MockLlmProvider()

    with tenant_context(tenant_a), pytest.raises(AppError) as error:
        await complete(HELP_REQUEST, provider=provider)

    assert error.value.code == ERR_AI_PURPOSE_NOT_CONFIGURED
    assert provider.calls == []
    assert await _rows(tenant_a) == []


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"LLM_MODEL_STAFF_HELP": "claude-haiku-5-5-20261101"}, "LLM_MODEL_STAFF_HELP"),
        ({"ANTHROPIC_API_KEY": ""}, "LLM_MODEL_STAFF_HELP"),
    ],
)
def test_startup_rejects_unusable_staff_help_configuration(
    staff_help_enabled: None, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str
) -> None:
    """Fail-fast старта (spec 0094 §10 PR 1): модель в прайс-листе и ключ её провайдера."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()

    with pytest.raises(SystemExit) as error:
        validate_configured_model()
    assert expected in str(error.value)


def test_startup_passes_with_usable_staff_help_configuration(staff_help_enabled: None) -> None:
    validate_configured_model()  # не бросает — иначе тест упал бы здесь
