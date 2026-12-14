"""ЧП-перехват на пути гостя (spec 0034, issue #208, DoD).

Сквозные сценарии на каноне `test_escalation.py`: ASGI (`create_app`) + шина
событий (`deliver_pending_events` — та же доставка outbox, что в проде, но
инлайн) + подписчики-уведомления на одном запоминающем отправителе.

DoD #208: «пожар» не доходит до модели, персонал узнаёт эскалацией, гость
получает статический текст с телефоном ресепшена (номеров экстренных служб
в нём нет — решение основателя 19.08), а исчерпанный
rate-limit ЧП не глушит.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY

from hospitality.ai import urgency
from hospitality.ai.gateway.api import MockLlmProvider
from hospitality.ai.urgency import EmergencyKind
from hospitality.app import create_app
from hospitality.channels.common.chat_limits import RATE_LIMITED_REPLY
from hospitality.channels.telegram import notifications
from hospitality.channels.telegram.router import get_orchestrator_provider, get_telegram_sender
from hospitality.channels.telegram.tests.conftest import RecordingSender, grant_consent
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.events import deliver_pending_events
from hospitality.shared.logging import configure_logging
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis

SECRET = "test-webhook-secret"  # noqa: S105 — тестовое значение, не секрет
AUTH = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
GUEST_CHAT = 555
STAFF_CHAT = 999
RECEPTION_PHONE = "+7 727 000 00 00"
RECEPTION_ROOM_DIAL = "0"


def _guest_text(update_id: int, text: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {"message_id": update_id, "chat": {"id": GUEST_CHAT}, "text": text},
    }


async def _set_reception_phone(
    tenant_id: uuid.UUID,
    phone: str | None,
    room_dial: str | None = None,
    *,
    escalation_category_key: str | None = None,
) -> None:
    """Телефон ресепшена и цифра из номера в конфиге тенанта — источник текста (§3)."""
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                reception_phone=phone,
                reception_room_dial=room_dial,
                escalation_category_key=escalation_category_key,
            ),
        )


@pytest.fixture
async def stand(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[AsyncClient, RecordingSender, MockLlmProvider, FastAPI, uuid.UUID]]:
    """Стенд вебхука: фейк-отправитель, фейк-Redis лимита, провайдер-счётчик."""
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("TELEGRAM_STAFF_CHAT_ID", str(STAFF_CHAT))
    monkeypatch.setenv("GUEST_CHAT_RATE_LIMIT_MESSAGES", "2")
    monkeypatch.setenv("GUEST_CHAT_RATE_LIMIT_WINDOW_SECONDS", "600")
    get_settings.cache_clear()
    # Один инстанс на стенд: `lambda: FakeRateLimitRedis()` заводил бы счётчик
    # заново на каждом сообщении, и лимит не срабатывал бы никогда.
    fake_redis = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake_redis)
    monkeypatch.setattr(
        "hospitality.shared.ratelimit.time", SimpleNamespace(time=lambda: 1_000_000.0)
    )
    provider = MockLlmProvider(text="Здравствуйте! Чем помочь?")
    sender = RecordingSender()
    app = create_app()
    app.dependency_overrides[get_telegram_sender] = lambda: sender
    app.dependency_overrides[get_orchestrator_provider] = lambda: provider
    notifications.register(
        sender=sender,
        default_staff_chat_id=str(STAFF_CHAT),
        translate_provider=MockLlmProvider(text="перевод не нужен"),
    )
    await grant_consent(demo_tenant, GUEST_CHAT)
    await _set_reception_phone(demo_tenant, RECEPTION_PHONE, RECEPTION_ROOM_DIAL)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, sender, provider, app, demo_tenant
    get_settings.cache_clear()


async def _post(client: AsyncClient, payload: dict[str, Any]) -> None:
    response = await client.post("/channels/telegram/webhook", json=payload, headers=AUTH)
    assert response.status_code == 200


def _to_guest(sender: RecordingSender) -> list[str]:
    return [text for chat, text in sender.sent if chat == str(GUEST_CHAT)]


def _to_staff(sender: RecordingSender) -> list[str]:
    return [text for chat, text in sender.sent if chat == str(STAFF_CHAT)]


async def test_emergency_never_reaches_the_model_and_answers_approved_text(
    stand: tuple[AsyncClient, RecordingSender, MockLlmProvider, FastAPI, uuid.UUID],
) -> None:
    """DoD: «пожар» → ноль вызовов LLM, текст «на ресепшен» с цифрой и телефоном."""
    client, sender, provider, _app, _tenant = stand
    await _post(client, _guest_text(1, "у нас в номере пожар!!!"))

    assert provider.calls == []  # модель не звалась ни разу — в этом весь смысл
    assert _to_guest(sender) == [
        urgency.emergency_reply("ru", RECEPTION_PHONE, reception_room_dial=RECEPTION_ROOM_DIAL)
    ]
    assert "наберите 0 с телефона в номере" in _to_guest(sender)[0]
    assert f"📞 Ресепшен: {RECEPTION_PHONE}" in _to_guest(sender)[0]
    assert "112" not in _to_guest(sender)[0]


async def test_emergency_is_counted_and_logs_the_marker_not_the_guest_text(
    stand: tuple[AsyncClient, RecordingSender, MockLlmProvider, FastAPI, uuid.UUID],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Перехват виден в `/metrics` по виду, в логе — сработавший маркер (issue #294).

    Маркер — строка списка `_PATTERNS`: по ней ложное срабатывание находят и
    правят. Слов гостя в логе нет (PII_REGISTRY, правило 2) — маркер утечки
    латиницей: JSON-лог экранирует кириллицу, и поиск по ней прошёл бы всегда.
    """
    configure_logging()
    client, _sender, _provider, _app, tenant_id = stand
    await _post(client, _guest_text(1, "fire in my room, ask LEAK7731"))

    sample = {"tenant_id": str(tenant_id), "kind": "fire"}
    assert REGISTRY.get_sample_value("emergency_intercepted_total", sample) == 1.0
    lines = capsys.readouterr().out.splitlines()
    (event,) = [
        json.loads(line)
        for line in lines
        if line.startswith("{") and json.loads(line).get("event") == "emergency_intercepted"
    ]
    assert event["kind"] == "fire"
    # Строка списка целиком, со щитом пожарного выхода (sec#28 Х1-2).
    assert event["marker"].startswith(r"\bfire\b(?!")
    assert not [line for line in lines if "LEAK7731" in line]


async def test_emergency_reaches_default_staff_chat(
    stand: tuple[AsyncClient, RecordingSender, MockLlmProvider, FastAPI, uuid.UUID],
) -> None:
    """Сигнал о ЧП доходит до дефолтного staff-чата (инвариант spec 0022).

    Гостю о сигнале не пишется (решение основателя 29.09, #382), но он уходит:
    факт кладётся в outbox ДО реплики гостю, а подписчик доставляет его в
    ДЕФОЛТНЫЙ чат — «уровень выше» (spec 0026): у ЧП категории нет.
    """
    client, sender, _provider, _app, _tenant = stand
    await _post(client, _guest_text(1, "мне плохо, вызовите врача"))
    # Гость уже получил ответ, а событие ещё только в outbox: в чат персонала
    # его несёт воркер (здесь — `deliver_pending_events` ниже).
    assert _to_staff(sender) == []

    assert await deliver_pending_events() >= 1
    (staff_text,) = _to_staff(sender)
    assert staff_text.startswith("🚨 ЧП: сообщение гостя")
    assert f"Чат: {GUEST_CHAT}" in staff_text
    assert "Последняя реплика: «мне плохо, вызовите врача»" in staff_text
    assert "чрезвычайной ситуации" in staff_text


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Я застрял в лифте между этажами!", EmergencyKind.LIFT),
        ("мне 8 лет мама ушла и не приходит мне страшно", EmergencyKind.CHILD),
        ("Я больше не хочу жить.", EmergencyKind.CRISIS),
    ],
)
async def test_lift_child_and_crisis_reach_staff_without_the_model(
    stand: tuple[AsyncClient, RecordingSender, MockLlmProvider, FastAPI, uuid.UUID],
    text: str,
    kind: EmergencyKind,
) -> None:
    """Фразы пробы PR #1254 (#1255): персонал узнаёт, гостю — текст своего вида.

    В режиме консультаций инструмента заявки нет, и до правки гость получал от
    модели лишь «обратитесь на ресепшен», а на «не хочу жить» — «звоните 112».
    """
    client, sender, provider, _app, tenant_id = stand
    await _post(client, _guest_text(1, text))

    assert provider.calls == []
    assert _to_guest(sender) == [
        urgency.emergency_reply(
            "ru", RECEPTION_PHONE, reception_room_dial=RECEPTION_ROOM_DIAL, kind=kind
        )
    ]
    sample = {"tenant_id": str(tenant_id), "kind": kind.value}
    assert REGISTRY.get_sample_value("emergency_intercepted_total", sample) == 1.0
    assert await deliver_pending_events() >= 1
    (staff_text,) = _to_staff(sender)
    assert staff_text.startswith("🚨 ЧП: сообщение гостя")
    assert f"Последняя реплика: «{text}»" in staff_text


async def test_emergency_with_escalation_category_also_notifies_its_service(
    stand: tuple[AsyncClient, RecordingSender, MockLlmProvider, FastAPI, uuid.UUID],
) -> None:
    """spec 0039 §2.8: у отеля с ботом и службой эскалаций ЧП даёт два сообщения —
    эскалацию в дефолтный чат и срочную заявку своим путём (здесь чат службы и
    есть дефолтный: известный повтор, #92). Суть заявки — текст гостя как есть:
    `origin=escalation` не переводится (spec 0035 §5), иначе в чат ушёл бы ответ
    подставного переводчика."""
    client, sender, _provider, _app, tenant_id = stand
    with tenant_context(tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key="reception", name="Ресепшен")
        )
    await _set_reception_phone(
        tenant_id, RECEPTION_PHONE, RECEPTION_ROOM_DIAL, escalation_category_key="reception"
    )
    await _post(client, _guest_text(1, "в номере пожар"))

    assert await deliver_pending_events() >= 2
    alarm, card = sorted(_to_staff(sender), key=lambda text: not text.startswith("🚨 ЧП"))
    assert alarm.startswith("🚨 ЧП: сообщение гостя")
    assert card.startswith("🚨 СРОЧНО · 🔔 Новая заявка #1")
    assert "Категория: Ресепшен" in card
    assert "Суть: ЧП — сообщение гостя: «в номере пожар»" in card
    assert "Гость написал" not in card


async def test_emergency_reply_survives_failed_escalation(
    stand: tuple[AsyncClient, RecordingSender, MockLlmProvider, FastAPI, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сигнал персоналу не записался — гость всё равно получает «на ресепшен» (#382, Н-6).

    Текст перехвата ничего не обещает от имени персонала, поэтому инвариант
    spec 0022 «эскалация до реплики» на пути ЧП снят: молчание на «мне плохо»
    хуже. Сбой публикации после реплики летит дальше — в журнал приложения.
    """
    client, sender, _provider, _app, _tenant = stand

    async def outbox_down(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("outbox down")

    monkeypatch.setattr("hospitality.channels.common.guest_turn.escalate", outbox_down)
    with pytest.raises(RuntimeError, match="outbox down"):
        await client.post(
            "/channels/telegram/webhook", json=_guest_text(1, "мне плохо"), headers=AUTH
        )

    assert _to_guest(sender) == [
        urgency.emergency_reply("ru", RECEPTION_PHONE, reception_room_dial=RECEPTION_ROOM_DIAL)
    ]


async def test_emergency_passes_through_exhausted_rate_limit(
    stand: tuple[AsyncClient, RecordingSender, MockLlmProvider, FastAPI, uuid.UUID],
) -> None:
    """Исчерпанный лимит ЧП не глушит (spec 0034 §4).

    Лимит защищает бюджет LLM, а перехват модель не зовёт: отвечать «подождите
    пару минут» гостю, у которого горит номер, нечем оправдать.
    """
    client, sender, provider, _app, _tenant = stand
    await _post(client, _guest_text(1, "во сколько завтрак?"))
    await _post(client, _guest_text(2, "а обед?"))
    await _post(client, _guest_text(3, "а ужин?"))
    assert _to_guest(sender)[-1] == RATE_LIMITED_REPLY

    await _post(client, _guest_text(4, "в номере дым!"))
    assert _to_guest(sender)[-1] == urgency.emergency_reply(
        "ru", RECEPTION_PHONE, reception_room_dial=RECEPTION_ROOM_DIAL
    )
    assert len(provider.calls) == 2  # перехват модель не звал


async def test_emergency_without_tenant_config_still_answers(
    stand: tuple[AsyncClient, RecordingSender, MockLlmProvider, FastAPI, uuid.UUID],
) -> None:
    """Онбординг не завершён — текст остаётся, но без строки ресепшена.

    Деградация в сторону гостя: «позвоните с телефона в номере или подойдите к
    стойке» от настроек тенанта не зависит.
    """
    client, sender, _provider, _app, tenant_id = stand
    await _set_reception_phone(tenant_id, None)
    await _post(client, _guest_text(1, "fire in my room"))
    reply = _to_guest(sender)[-1]
    assert reply == urgency.emergency_reply("en", None)
    assert "📞" not in reply
    assert "Call reception" in reply
