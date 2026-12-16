"""Конфиг бюджетов подразделений (spec 0093 §2, §9): умолчания §9, пороги, раздел только с
записками, онбординг не стирает настроенное (класс #177)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from hospitality.platform.budget_config import BudgetOverrun, BudgetPeriod, BudgetSettings
from hospitality.platform.config import HotelProfile, TenantConfig
from hospitality.tools.onboard_tenant import TenantProfile, build_config


def _config(**fields: Any) -> TenantConfig:
    return TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            **fields,
        }
    )


def test_defaults_are_the_table_of_section_9() -> None:
    config = _config()

    assert config.budgets_enabled is False
    assert config.budgets == BudgetSettings(
        period=BudgetPeriod.MONTH,
        carry_over=True,
        alert_thresholds=(80, 100),
        overrun=BudgetOverrun.WARN,
    )


@pytest.mark.parametrize("thresholds", [(), (100, 80), (80, 80), (0,), (50, 80, 100, 120)])
def test_alert_thresholds_are_one_to_three_ascending_percentages(
    thresholds: tuple[int, ...],
) -> None:
    with pytest.raises(ValidationError):
        BudgetSettings(alert_thresholds=thresholds)


def test_budgets_need_memos() -> None:
    with pytest.raises(ValidationError, match="budgets_enabled requires memos_enabled"):
        _config(budgets_enabled=True)
    assert _config(budgets_enabled=True, memos_enabled=True).budgets_enabled


def test_onboarding_keeps_budgets_of_existing_tenant() -> None:
    profile = TenantProfile.model_validate(
        {
            "city": "Almaty",
            "country_code": "KZ",
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "request_reminder_after_minutes": 30,
            "categories": [{"key": "housekeeping", "name": "Уборка"}],
        }
    )
    fresh = build_config(profile, reception_phone=None, previous=None)
    configured = fresh.model_copy(
        update={
            "memos_enabled": True,
            "budgets_enabled": True,
            "budgets": BudgetSettings(
                period=BudgetPeriod.QUARTER, overrun=BudgetOverrun.CONTROLLER
            ),
        }
    )

    kept = build_config(profile, reception_phone=None, previous=configured)

    assert (fresh.budgets_enabled, fresh.budgets) == (False, BudgetSettings())
    assert (kept.budgets_enabled, kept.budgets) == (True, configured.budgets)
