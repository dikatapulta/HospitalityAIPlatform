"""Плашка учебного режима раздела «Продажи» по адаптеру почты (spec 0100 §1, #1523) и по тому,
принимает ли отель отчёты Opera (#1522)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from hospitality.platform.config import HotelProfile, TenantConfig
from hospitality.platform.config_schema import PmsSource
from hospitality.shared.config import get_settings
from hospitality.staff_portal import sales


def _config(pms_source: PmsSource = "manual") -> TenantConfig:
    return TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        pms_source=pms_source,
    )


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


def test_fake_mailbox_says_letters_do_not_leave(backend: pytest.MonkeyPatch) -> None:
    backend.setenv("MAILBOX_BACKEND", "fake")
    assert sales.training_notice(_config()) == sales.TRAINING_NOTICE
    assert "не уходят" in sales.training_notice(_config())


def test_live_mailbox_says_letters_do_leave(backend: pytest.MonkeyPatch) -> None:
    backend.setenv("MAILBOX_BACKEND", "imap_smtp")
    notice = sales.training_notice(_config())
    assert notice == sales.TRAINING_NOTICE_LIVE_MAIL
    assert "не уходят" not in notice and "уходят клиентам" in notice


@pytest.mark.parametrize("mailbox", ["fake", "imap_smtp"])
def test_hotel_with_opera_reports_is_not_told_there_is_no_opera_data(
    backend: pytest.MonkeyPatch, mailbox: str
) -> None:
    backend.setenv("MAILBOX_BACKEND", mailbox)
    backend.setenv("PMS_BACKEND", "opera_report")
    notice = sales.training_notice(_config("opera_report"))
    assert "Данные Opera — из её последних отчётов" in notice
    assert "данных Opera" not in notice
    assert ("не уходят" in notice) is (mailbox == "fake")
    assert "данных Opera" in sales.training_notice(_config())  # этот отель отчётов не шлёт
