"""Учебная тревога по деньгам (spec 0090 §6, шаг 4 #1211): отель у дневного потолка шлюза.

Моделей не зовёт и стоит $0. Расход суток тестового отеля `played-guest-drill` доводится
до потолка вызовом шлюза через Fake-адаптер (в журнале — провайдер `mock`), затем гость
задаёт вопрос через настоящий вход веб-канала. Печатается, что увидел гость, дошла ли
карточка до персонала и что разослал бы алертер — теми же правилами, что живой
(`alerter.build_monitor`), по тексту метрик, который отдаёт `/metrics`. Telegram не
трогается: сообщения алертера только печатаются.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from decimal import ROUND_UP, Decimal
from typing import Final

from httpx import ASGITransport, AsyncClient
from prometheus_client import generate_latest

from hospitality.ai.gateway import api as gateway
from hospitality.app import create_app
from hospitality.channels.web.router import get_web_llm_provider
from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.alerter import build_monitor
from hospitality.tools.alerter_probe import probe_from_metrics
from hospitality.tools.played_guest_dialog import GUEST_BASE_URL, check_in_guest
from hospitality.tools.played_guest_hotels import TestHotel, ensure_hotel, spent_today

DRILL_SLUG: Final = "played-guest-drill"
DRILL_ROOM: Final = "7099"
DRILL_QUESTION: Final = "Во сколько завтрак?"
EXPECTED_ALERTS: Final = ("ERR-OPS-006", "ERR-OPS-010")
# Цена выхода Fake-модели по прайс-листу (`claude-opus-4-8`): из неё — число токенов.
_FAKE_OUTPUT_USD_PER_TOKEN: Final = Decimal("25") / Decimal(1_000_000)


@dataclass
class DrillReport:
    budget_usd: Decimal
    spent_usd: Decimal = Decimal(0)
    replies: list[str] = field(default_factory=list)
    cards: int = 0
    model_called: bool = False
    alerts: list[str] = field(default_factory=list)

    @property
    def fired(self) -> list[str]:
        return [code for code in EXPECTED_ALERTS if any(code in text for text in self.alerts)]

    @property
    def passed(self) -> bool:
        return not self.model_called and bool(self.replies) and self.fired == list(EXPECTED_ALERTS)

    def lines(self) -> list[str]:
        mark = {True: "✓", False: "✗"}
        lines = [
            f"Учебная тревога по деньгам · {DRILL_SLUG} · потолок суток ${self.budget_usd:.2f}",
            f"1. Расход суток: ${self.spent_usd:.4f} (Fake-вызов шлюза, провайдер mock)",
            f"2. Гость: «{DRILL_QUESTION}» → бот: " + " | ".join(f"«{r}»" for r in self.replies),
            f"   {mark[not self.model_called]} модель гостя не звалась",
            f"3. Карточек эскалации у проживания: {self.cards}",
        ]
        fired = ", ".join(f"{mark[code in self.fired]} {code}" for code in EXPECTED_ALERTS)
        lines.append(f"4. Алертер: {fired}")
        lines += [f"   {text}".replace("\n", "\n   ") for text in self.alerts]
        lines.append("Итог: ✓" if self.passed else "Итог: ✗")
        return lines


async def run_drill() -> DrillReport:
    settings = get_settings()
    report = DrillReport(budget_usd=Decimal(str(settings.llm_tenant_daily_budget_usd)))
    hotel = await ensure_hotel(DRILL_SLUG)
    await _spend_to_budget(hotel, report.budget_usd)
    report.spent_usd = await spent_today(hotel)
    guest_model = gateway.MockLlmProvider(text="Модель не должна была вызываться.")
    app = create_app()
    app.dependency_overrides[get_web_llm_provider] = lambda: guest_model
    stay = await check_in_guest(hotel, DRILL_ROOM)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=GUEST_BASE_URL) as guest:
            chat = f"/g/{hotel.slug}/{DRILL_ROOM}"
            await guest.get(chat)
            await guest.post(f"{chat}/session", json={"code": stay.access_code})
            message = {"text": DRILL_QUESTION, "client_message_id": str(uuid.uuid4())}
            sent = await guest.post(f"{chat}/messages", json=message)
            report.replies = [str(reply) for reply in sent.json().get("replies", [])]
        with tenant_context(hotel.tenant_id):
            cards = await requests_api.list_open_requests(limit=100, room_number=DRILL_ROOM)
            report.cards = sum(card.stay_id == stay.stay.id for card in cards)
    finally:
        with tenant_context(hotel.tenant_id):
            await guests_api.check_out(stay.stay.id)
    report.model_called = bool(guest_model.calls)
    report.alerts = await _alerts_for(hotel)
    return report


async def _spend_to_budget(hotel: TestHotel, budget_usd: Decimal) -> None:
    """Довести расход суток до потолка одним Fake-вызовом; уже у потолка — ничего."""
    remaining = budget_usd - await spent_today(hotel)
    if remaining <= 0:
        return
    tokens = int((remaining / _FAKE_OUTPUT_USD_PER_TOKEN).to_integral_value(rounding=ROUND_UP))
    with tenant_context(hotel.tenant_id):
        try:
            await gateway.complete(
                gateway.LlmRequest(messages=[gateway.LlmMessage(role="user", content="drill")]),
                provider=gateway.MockLlmProvider(model="claude-opus-4-8", output_tokens=tokens),
            )
        except AppError as error:
            # Резерв самого вызова уже не помещается — отель и так у потолка.
            if error.code != gateway.ERR_AI_BUDGET_EXCEEDED:
                raise


async def _alerts_for(hotel: TestHotel) -> list[str]:
    """Сообщения алертера об этом отеле по снимку метрик, как после scrape `/metrics`."""
    await gateway.refresh_budget_metrics()
    await gateway.refresh_call_outcome_metrics()
    probe = probe_from_metrics(
        generate_latest().decode(),
        ready_ok=True,
        ready_detail="",
        backup=None,
        disk=None,
        offsite=None,
        raid=None,
    )
    messages = build_monitor(get_settings()).evaluate(probe, now=time.monotonic())
    return [text for text in messages if str(hotel.tenant_id) in text]
