"""Назначение `complaints` — перевод жалобы гостя для персонала (spec 0119 §6, #1939).

Общие свойства назначений (свой бюджет, отказ без модели) держат тесты соседей; здесь — потолок,
модель по умолчанию выключена и сверка старта.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from hospitality.ai.gateway.api import validate_configured_model
from hospitality.ai.gateway.purposes import purpose_settings
from hospitality.shared.config import get_settings


def test_off_by_default_with_a_ten_cent_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LLM_MODEL_COMPLAINTS", "LLM_COMPLAINTS_DAILY_BUDGET_USD"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    try:
        config = purpose_settings("complaints", get_settings())
    finally:
        get_settings.cache_clear()
    assert (config.model, config.daily_budget_usd) == ("", Decimal("0.1"))


@pytest.mark.parametrize(("model", "key"), [("claude-haiku-9", "sk"), ("claude-haiku-5-5", "")])
def test_startup_rejects_unusable_configuration(
    monkeypatch: pytest.MonkeyPatch, model: str, key: str
) -> None:
    for name in ("MENTOR", "DOCUMENTS", "SHOWROOM", "IDEAS", "MEMOS", "STAFF_HELP", "SALES"):
        monkeypatch.setenv(f"LLM_MODEL_{name}", "")
    monkeypatch.setenv("LLM_MODEL_REVIEWS", "")
    monkeypatch.setenv("LLM_MODEL", "claude-sonnet-5")
    monkeypatch.setenv("LLM_MODEL_COMPLAINTS", model)
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit, match="LLM_MODEL_COMPLAINTS"):
            validate_configured_model()
    finally:
        get_settings.cache_clear()
