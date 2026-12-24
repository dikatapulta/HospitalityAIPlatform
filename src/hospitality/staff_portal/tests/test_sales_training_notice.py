"""Плашка учебного режима раздела «Продажи» по адаптеру почты (spec 0100 §1, #1523)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from hospitality.shared.config import get_settings
from hospitality.staff_portal import sales


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


def test_fake_mailbox_says_letters_do_not_leave(backend: pytest.MonkeyPatch) -> None:
    backend.setenv("MAILBOX_BACKEND", "fake")
    assert sales.training_notice() == sales.TRAINING_NOTICE
    assert "не уходят" in sales.training_notice()


def test_live_mailbox_says_letters_do_leave(backend: pytest.MonkeyPatch) -> None:
    backend.setenv("MAILBOX_BACKEND", "imap_smtp")
    notice = sales.training_notice()
    assert notice == sales.TRAINING_NOTICE_LIVE_MAIL
    assert "не уходят" not in notice and "уходят клиентам" in notice
