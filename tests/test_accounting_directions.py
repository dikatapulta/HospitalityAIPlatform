"""Направления порта учётной системы: место адаптера, этап обмена, настройка отеля (ADR-029).

Без базы и сети: адаптер-заглушка называет свои этапы, `exchange_mode` выбирает меньшее из
конфига и умений адаптера; `TenantConfig.accounting` не принимает этап, которого у
направления не бывает.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from hospitality.integrations.accounting import FakeAccountingAdapter, OneCXlsxAccountingAdapter
from hospitality.platform.accounting_config import AccountingSettings
from hospitality.platform.config import TenantConfig
from hospitality.shared.ports.accounting.budgets import get_budgets_accounting
from hospitality.shared.ports.accounting.core import (
    DIRECTION_MODES,
    ERR_ACCOUNTING_MODE_UNSUPPORTED,
    AccountingDirection,
    AccountingNotConfiguredError,
    AdapterSlot,
    ExchangeMode,
    exchange_mode,
)
from hospitality.shared.ports.accounting.documents import get_documents_accounting
from hospitality.shared.ports.accounting.port import accounting_or_none, set_accounting
from hospitality.shared.ports.accounting.sales import get_sales_accounting
from hospitality.shared.ports.accounting.timesheet import get_timesheet_accounting

SALES = AccountingDirection.SALES


class _ReadingAdapter:
    """Умеет читать продажи по OData, черновиков не умеет."""

    backend = "stub"

    def capabilities(self, direction: AccountingDirection) -> frozenset[ExchangeMode]:
        if direction is SALES:
            return frozenset({ExchangeMode.FILE, ExchangeMode.ODATA_READ})
        return frozenset({ExchangeMode.FILE})

    async def check(self) -> bool:
        return True


@pytest.fixture
def restore_accounting() -> Iterator[None]:
    previous = accounting_or_none()
    try:
        yield
    finally:
        if previous is not None:
            set_accounting(previous)


def test_set_accounting_puts_one_adapter_into_every_direction(restore_accounting: None) -> None:
    adapter = FakeAccountingAdapter()

    set_accounting(adapter)

    assert accounting_or_none() is adapter
    getters = (
        get_documents_accounting,
        get_timesheet_accounting,
        get_budgets_accounting,
        get_sales_accounting,
    )
    assert all(getter() is adapter for getter in getters)


def test_empty_slot_is_a_build_error() -> None:
    with pytest.raises(AccountingNotConfiguredError, match="sales"):
        AdapterSlot[object](SALES).get()


def test_configured_mode_works_when_the_adapter_can() -> None:
    with capture_logs() as logs:
        mode = exchange_mode(_ReadingAdapter(), SALES, ExchangeMode.ODATA_READ)

    assert mode is ExchangeMode.ODATA_READ and logs == []


def test_mode_the_adapter_cannot_falls_to_the_next_below_with_a_code() -> None:
    with capture_logs() as logs:
        reading = exchange_mode(_ReadingAdapter(), SALES, ExchangeMode.ODATA_DRAFTS)
        filed = exchange_mode(OneCXlsxAccountingAdapter(), SALES, ExchangeMode.ODATA_READ)

    assert (reading, filed) == (ExchangeMode.ODATA_READ, ExchangeMode.FILE)
    assert [(log["error_code"], log["mode"], log["backend"]) for log in logs] == [
        (ERR_ACCOUNTING_MODE_UNSUPPORTED, "odata_read", "stub"),
        (ERR_ACCOUNTING_MODE_UNSUPPORTED, "file", "onec_xlsx"),
    ]


def test_file_mode_never_logs() -> None:
    with capture_logs() as logs:
        for direction in AccountingDirection:
            assert exchange_mode(FakeAccountingAdapter(), direction, ExchangeMode.FILE) is (
                ExchangeMode.FILE
            )

    assert logs == []


def test_every_direction_knows_its_modes_and_has_file() -> None:
    assert set(DIRECTION_MODES) == set(AccountingDirection)
    assert all(ExchangeMode.FILE in modes for modes in DIRECTION_MODES.values())


def test_tenant_settings_default_to_file_everywhere() -> None:
    settings = TenantConfig.model_validate(
        {
            "profile": {"city": "Алматы", "country_code": "KZ"},
            "timezone": "Asia/Almaty",
            "default_language": "ru",
        }
    ).accounting

    assert settings == AccountingSettings()
    assert {settings.mode(direction) for direction in AccountingDirection} == {ExchangeMode.FILE}


def test_tenant_settings_keep_a_mode_per_direction() -> None:
    settings = AccountingSettings.model_validate({"directions": {"sales": "odata_read"}})

    assert settings.mode(SALES) is ExchangeMode.ODATA_READ
    assert settings.mode(AccountingDirection.TIMESHEET) is ExchangeMode.FILE


@pytest.mark.parametrize(
    ("direction", "mode"),
    [("documents", "odata_read"), ("budgets", "odata_drafts"), ("sales", "push")],
)
def test_tenant_settings_reject_a_mode_the_direction_does_not_have(
    direction: str, mode: str
) -> None:
    with pytest.raises(ValidationError):
        AccountingSettings.model_validate({"directions": {direction: mode}})


def test_tenant_settings_reject_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        AccountingSettings.model_validate({"mode": "file"})
