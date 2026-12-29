"""Порты без своей проверки делом (#1754): строка — `check()` живого адаптера.

Хранилище файлов, антивирус и уведомления проверяются делом — `release_check_probes.py`; здесь
остальные порты `shared/ports/`. Адаптер собирает та же функция, что у composition root.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, Protocol

from hospitality.integrations.accounting import build_accounting
from hospitality.integrations.exchange_rates import build_exchange_rates
from hospitality.integrations.mailbox import build_mailbox
from hospitality.integrations.market_report import build_market_report_reader
from hospitality.integrations.news_feed import build_news_feed
from hospitality.integrations.payments import build_payments
from hospitality.integrations.pms import build_pms
from hospitality.integrations.speech import build_speech
from hospitality.integrations.text_anonymizer import build_text_anonymizer
from hospitality.integrations.time_clock import build_time_clock
from hospitality.integrations.weather import build_weather
from hospitality.modules.guests.api import MAX_GUESTS_PER_STAY
from hospitality.shared.config import Settings
from hospitality.tools.release_check_rules import PORT_LINES
from hospitality.tools.release_check_table import Line, fail, off, ok


class _Checkable(Protocol):
    backend: str

    async def check(self) -> bool: ...


# `None` — функция порта на сервере не поднята: выключатель снят или годного адаптера нет.
GENERIC_PORTS: Final[dict[str, Callable[[Settings], _Checkable | None]]] = {
    "pms": lambda settings: build_pms(settings, max_guests=MAX_GUESTS_PER_STAY),
    "time_clock": build_time_clock,
    "mailbox": build_mailbox,
    "weather": build_weather,
    "exchange_rates": build_exchange_rates,
    "speech": build_speech,
    "accounting": lambda _settings: build_accounting(),
    "payments": build_payments,
    "news_feed": build_news_feed,
    "market_report": lambda _settings: build_market_report_reader(),
    "text_anonymizer": build_text_anonymizer,
}


async def port_line(port: str, settings: Settings) -> Line:
    line = PORT_LINES[port]
    adapter = GENERIC_PORTS[port](settings)
    if adapter is None:
        return off(line.name, "не поднят: функция выключена или живого адаптера нет")
    if adapter.backend == "fake":
        setting = line.backend_setting
        return off(line.name, f"{setting.upper()}=fake" if setting else "адаптер один — Fake")
    if await adapter.check():
        return ok(line.name, f"{adapter.backend}: {line.answers}")
    return fail(line.name, f"{adapter.backend}: не отвечает — integrations/{port}/README.md")
