"""Письма до заезда в тестах (spec 0101 §6): отель с письмами, часы, отчёт с почтой, ящик.

Отель, Fake PMS и чтение приглашений — `prearrival_hotel.py`. Часы двигает тест: расписание,
тихие часы и повторы зависят от них, а календарь CI — нет.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from hospitality.integrations.mailbox import FakeMailboxAdapter
from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.platform.config import load_tenant_config, store_tenant_config
from hospitality.platform.prearrival_config import PrearrivalConfig
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.mailbox import OutgoingMail
from hospitality.shared.ports.pms import PmsArrivalRow
from tests.conftest import TEST_FILE_ENCRYPTION_KEY
from tests.prearrival_hotel import ZONE, add_hotel

MAILBOX = "reception@hotel.example"
EMAIL = "guest@example.com"
# Среда; заезд — четверг. Время отеля — Алматы.
ARRIVAL = date(2027, 1, 14)
_CLOCKED = (
    "hospitality.modules.prearrival.letters",
    "hospitality.modules.prearrival.sync",
    "hospitality.integrations.pms.fake",
)


class Clock:
    """Часы шага писем, сверки и Fake PMS: `at(12, 5)` — накануне заезда, время отеля."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)
        self.at(12, 5)

    def at(self, hour: int, minute: int = 0, *, day: date = ARRIVAL - timedelta(days=1)) -> None:
        self.now = datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZONE).astimezone(UTC)

    def forward(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def clock() -> Iterator[Clock]:
    clock = Clock()
    with pytest.MonkeyPatch.context() as patch:
        for module in _CLOCKED:
            patch.setattr(f"{module}.utc_now", lambda: clock.now)
        yield clock


@pytest.fixture
def field_key() -> Iterator[None]:
    """Ключ шифрования полей — тестовый; своим `MonkeyPatch.context()` (канон conftest)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FILE_ENCRYPTION_KEY", TEST_FILE_ENCRYPTION_KEY)
        get_settings.cache_clear()
        try:
            yield
        finally:
            get_settings.cache_clear()


async def configure(hotel: uuid.UUID, **fields: Any) -> None:
    """Поменять настройки самозаселения отеля — как владелец конфига."""
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, hotel)
        prearrival = PrearrivalConfig.model_validate(config.prearrival.model_dump() | fields)
        await store_tenant_config(
            session, hotel, config.model_copy(update={"prearrival": prearrival})
        )


@pytest.fixture
async def letters_hotel(canonical_database: None, field_key: None, clock: Clock) -> uuid.UUID:
    """Отель с Opera, ссылками заезда и письмами в `auto`; на часах — 12:05 накануне заезда."""
    hotel = await add_hotel("hotel-letters")
    await configure(hotel, messages="auto", mailbox=MAILBOX)
    return hotel


def booking(
    ref: str, email: str | None = EMAIL, *, lang: str | None = None, arrival: date = ARRIVAL
) -> PmsArrivalRow:
    return PmsArrivalRow(booking_ref=ref, arrival=arrival, email=email, lang=lang)


async def report(pms: FakePmsAdapter, hotel: uuid.UUID, clock: Clock, *rows: PmsArrivalRow) -> None:
    """Отель прислал отчёт заездов, воркер его сверил."""
    pms.set_arrivals(hotel, rows, taken_at=clock.now)
    await prearrival_api.sync_arrivals_from_pms()


def letters(mailbox: FakeMailboxAdapter, hotel: uuid.UUID) -> list[OutgoingMail]:
    return list(mailbox.sent(hotel, MAILBOX).values())


def recipients(mailbox: FakeMailboxAdapter, hotel: uuid.UUID) -> list[str]:
    return sorted(mail.to_addresses[0] for mail in letters(mailbox, hotel))
