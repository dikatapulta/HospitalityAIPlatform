"""Task 0018: Sentry получает необработанные ошибки с контекстом (§10.4).

Транспорт подменяется in-memory перехватом — реальный DSN и сеть не нужны.
Порядок фикстур в сигнатуре важен: init_sentry должен отработать ДО
create_app, чтобы интеграции Starlette/FastAPI инструментировали приложение.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Iterator

import httpx
import pytest
import sentry_sdk
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sentry_sdk.types import Breadcrumb, Event
from starlette.datastructures import Headers
from starlette.types import Scope

from hospitality.app import create_app
from hospitality.channels.telegram.client import HttpxTelegramSender
from hospitality.shared.config import Settings, get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.shared.sentry import add_context_tags, init_sentry, strip_breadcrumb
from hospitality.shared.telegram_api import TelegramApiError
from hospitality.worker import run_slow_lane

TEST_TENANT_ID = uuid.uuid4()


class CapturingTransport(Transport):
    """In-memory транспорт: события складываются в список вместо сети,
    типы всех отправленных элементов (`event`, `log` …) — в `item_types`."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[Event] = []
        self.item_types: list[str | None] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.item_types.extend(item.type for item in envelope.items)
        event = envelope.get_event()
        if event is not None:
            self.events.append(event)


class _GuestMessage(BaseModel):
    """Форма тела веб-чата гостя: `{"text": "…"}`."""

    text: str


@pytest.fixture
def captured_sentry_events() -> Iterator[list[Event]]:
    transport = CapturingTransport()
    init_sentry(
        Settings(sentry_dsn="https://public@sentry.invalid/1", sentry_environment="test"),
        transport=transport,
    )
    yield transport.events
    sentry_sdk.get_client().flush()
    # Глобальный клиент не должен протекать в другие тесты процесса.
    sentry_sdk.get_global_scope().set_client(None)


@pytest.fixture
def sentry_app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """Приложение настоящим composition root, но с фейковым резолвером тенанта:
    контекст тенанта устанавливает настоящий TenantContextMiddleware — тест
    проверяет тот же путь биндинга, что и на staging (без БД)."""

    async def fake_resolver(scope: Scope) -> uuid.UUID | None:
        if Headers(scope=scope).get("Authorization") == "Bearer sentry-test-token":
            return TEST_TENANT_ID
        return None

    monkeypatch.setattr("hospitality.app.resolve_tenant_from_service_token", fake_resolver)
    app = create_app()

    @app.get("/sentry-boom")
    async def sentry_boom() -> None:
        raise RuntimeError("sentry test explosion")

    @app.get("/sentry-expected")
    async def sentry_expected() -> None:
        raise AppError(code="ERR-TEST-001", message="expected error", status_code=418)

    @app.post("/sentry-boom-with-body")
    async def sentry_boom_with_body(body: _GuestMessage) -> None:
        del body
        raise RuntimeError("sentry test explosion after the body was parsed")

    return app


def test_unhandled_error_reaches_sentry_with_tenant_and_correlation_id(
    captured_sentry_events: list[Event], sentry_app: FastAPI
) -> None:
    client = TestClient(sentry_app, raise_server_exceptions=False)

    response = client.get("/sentry-boom", headers={"Authorization": "Bearer sentry-test-token"})
    sentry_sdk.get_client().flush()

    assert response.status_code == 500
    assert captured_sentry_events, "необработанная ошибка обязана породить событие"
    for event in captured_sentry_events:
        tags = event.get("tags", {})
        assert tags.get("tenant_id") == str(TEST_TENANT_ID)
        assert tags.get("correlation_id") == response.headers["X-Correlation-ID"]
        assert event.get("environment") == "test"


def test_expected_app_error_does_not_create_sentry_event(
    captured_sentry_events: list[Event], sentry_app: FastAPI
) -> None:
    """AppError — ожидаемая ошибка (§10.5): её диагностирует каталог, не трекер."""
    client = TestClient(sentry_app)

    response = client.get("/sentry-expected")
    sentry_sdk.get_client().flush()

    assert response.status_code == 418
    assert captured_sentry_events == []


def test_empty_dsn_leaves_sentry_disabled() -> None:
    init_sentry(Settings(sentry_dsn=""))

    assert not sentry_sdk.get_client().is_active()


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/w/hotel-astana/b/", "/w/hotel-astana/b/***"),
        # Ссылка-приглашение сотрудника (spec 0033 §3.4, PR F): тот же канал
        # утечки, тот же щит — новый секрет в пути обязан пройти через него.
        ("/staff/invite/", "/staff/invite/***"),
    ],
)
def test_before_send_masks_secret_path_in_request_url(path: str, expected: str) -> None:
    """URL запроса кладёт интеграция Starlette, и `send_default_pii=False` его не
    режет: токен уехал бы в трекер живым (§11, ревью PR #155)."""
    token = "x7Kq9vLm2pR4tZ-live-credential"
    event: Event = {"request": {"url": f"https://necturn.com{path}{token}"}}

    masked = add_context_tags(event, {})

    assert masked["request"]["url"] == f"https://necturn.com{expected}"


def test_before_send_leaves_ordinary_urls_intact() -> None:
    event: Event = {"request": {"url": "https://necturn.com/g/hotel-astana/101/messages"}}

    assert add_context_tags(event, {})["request"]["url"] == (
        "https://necturn.com/g/hotel-astana/101/messages"
    )


def test_before_send_drops_referer_with_secret_path() -> None:
    """Список чувствительных заголовков SDK (cookie, authorization, x-real-ip …)
    `referer` не содержит, а браузер шлёт в нём ПОЛНЫЙ адрес страницы: гость на
    экране согласия отдаёт свой токен и в запросе привязки, и при переходе по
    ссылке на политику (ревью PR #155). С #972 заголовок не доезжает вовсе —
    белый список `before_send`."""
    token = "x7Kq9vLm2pR4tZ-live-credential"
    event: Event = {
        "request": {"headers": {"referer": f"https://necturn.com/w/hotel-astana/b/{token}"}}
    }

    headers = add_context_tags(event, {})["request"]["headers"]

    assert headers == {}


@pytest.mark.parametrize("subpath", ["", "/session", "/room"])
def test_bind_link_token_reaches_sentry_nowhere_in_the_event(
    captured_sentry_events: list[Event],
    sentry_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    subpath: str,
) -> None:
    """Проверка ПОЛНОТЫ, а не отдельного поля: токен не должен встречаться нигде
    в событии. Путь запроса уезжает в Sentry не только как `request.url` —
    ещё заголовком `referer` и локальными переменными фреймов стектрейса
    (ревью PR #155).

    Падение на GET — это момент, когда токен заведомо ЖИВОЙ: страница согласия
    открыта, кнопка не нажата, потребляет ссылку только POST (spec 0033 §6). Подпути —
    нажатие кнопки: с листка и со ссылки заезда (spec 0101 §4).
    """

    async def exploding_resolve_hotel(tenant_slug: str) -> tuple[uuid.UUID, str]:
        del tenant_slug
        raise RuntimeError("db blip while the guest reads the consent screen")

    # Страница ссылки (`bind_page`) зовёт `resolve_hotel`; подмена `resolve_tenant`
    # не срабатывала, и 500 тесту давала пустая база CI, а не этот сбой (#1052).
    monkeypatch.setattr("hospitality.channels.web.service.resolve_hotel", exploding_resolve_hotel)
    client = TestClient(sentry_app, raise_server_exceptions=False)
    # Токен случайный, а не литерал: TestClient зовёт приложение из этого же
    # стека, а Sentry прикладывает к фрейму строки исходника — литерал совпал бы
    # сам с собой и проверка перестала бы что-либо значить.
    token = uuid.uuid4().hex
    path = f"/w/hotel-astana/b/{token}"

    headers = {"Referer": f"https://necturn.com{path}"}
    if subpath:
        response = client.post(path + subpath, headers=headers, json={})
    else:
        response = client.get(path, headers=headers)
    sentry_sdk.get_client().flush()

    assert response.status_code == 500
    assert captured_sentry_events, "необработанная ошибка обязана породить событие"
    dumps = [json.dumps(event, default=str) for event in captured_sentry_events]
    assert any("db blip" in dump for dump in dumps), "500 дал не подстроенный сбой"
    for dump in dumps:
        assert token not in dump, "токен утёк в событие Sentry"


def test_bind_link_token_reaches_sentry_nowhere_when_failure_precedes_routing(
    captured_sentry_events: list[Event], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Тот же токен, но падение ДО роутинга — в middleware.

    Тест выше роняет запрос внутри обработчика, где маршрут уже совпал и имя
    транзакции — шаблон `/w/{tenant_slug}/b/{token}`. Пока маршрута в ASGI-scope
    нет, интеграция берёт имя транзакции из СЫРОГО URL
    (`_get_transaction_name_and_source`, `transaction_info.source = "url"`) —
    четвёртое поле, которым живой токен уезжает в трекер (ревью PR #155).
    """

    async def exploding_resolver(scope: Scope) -> uuid.UUID | None:
        del scope
        raise RuntimeError("resolver blip before the router matched the route")

    # Патч ДО сборки приложения: цепочку резолверов composition root читает
    # один раз, в create_app.
    monkeypatch.setattr("hospitality.app.resolve_tenant_from_service_token", exploding_resolver)
    client = TestClient(create_app(), raise_server_exceptions=False)
    token = uuid.uuid4().hex  # случайный — по той же причине, что и в тесте выше
    path = f"/w/hotel-astana/b/{token}"

    response = client.get(path, headers={"Referer": f"https://necturn.com{path}"})
    sentry_sdk.get_client().flush()

    assert response.status_code == 500
    assert captured_sentry_events, "необработанная ошибка обязана породить событие"
    for event in captured_sentry_events:
        assert token not in json.dumps(event, default=str), "токен утёк в событие Sentry"


def test_http_breadcrumb_keeps_only_scheme_and_host() -> None:
    """Адрес подписки на веб-пуш — идентификатор телефона сотрудника: в
    хлебных крошках исходящих запросов от него остаются только схема и хост
    (ревью PR #501, Н-4) — в воркере крошки копятся и уходят с любым ERROR."""
    crumb: Breadcrumb = {
        "type": "http",
        "category": "httplib",
        "data": {
            "url": "https://fcm.googleapis.com/fcm/send/device-token-secret",
            "http.query": "token=device-token-secret",
            "http.fragment": "x",
            "http.method": "POST",
            "http.response.status_code": 201,
        },
    }

    stripped = strip_breadcrumb(crumb, {})

    assert stripped["data"] == {
        "url": "https://fcm.googleapis.com",
        "http.method": "POST",
        "http.response.status_code": 201,
    }


def test_guest_request_body_reaches_sentry_nowhere(
    captured_sentry_events: list[Event], sentry_app: FastAPI
) -> None:
    """Тело запроса — сырой текст гостя до маскирования карт (spec 0031), у
    вебхука Telegram — update с именем гостя. Умолчание SDK (`"medium"`, до
    10 КБ) кладёт его в `request.data` каждого события запроса (#433)."""
    client = TestClient(sentry_app, raise_server_exceptions=False)
    # Маркер латиницей: json.dumps экранирует кириллицу, и проверка «нет в
    # событии» на кириллическом маркере прошла бы всегда.
    guest_text = f"room 305 guest card {uuid.uuid4().hex}"

    response = client.post("/sentry-boom-with-body", json={"text": guest_text})
    sentry_sdk.get_client().flush()

    assert response.status_code == 500
    assert captured_sentry_events, "необработанная ошибка обязана породить событие"
    for event in captured_sentry_events:
        assert guest_text not in json.dumps(event, default=str), "текст гостя утёк в Sentry"


def _bot_token() -> tuple[str, str]:
    """Токен формы Bot API и его секретная часть. Случайный, а не литерал:
    Sentry прикладывает к событию строки исходника."""
    secret = uuid.uuid4().hex
    return f"{uuid.uuid4().int % 10**9}:{secret}", secret


def _log_failure_like_the_worker(error: Exception) -> None:
    """Обе дороги исключения в Sentry: крошка WARNING-лога с `error=str(error)`
    и текст исключения ERROR-события (`event_delivery_failed` воркера)."""
    configure_logging()
    logger = get_logger(module="tests.test_sentry")
    try:
        raise error
    except type(error):
        logger.warning("telegram_send_failed", error=str(error))
        logger.error("event_delivery_failed", exc_info=True)
    sentry_sdk.get_client().flush()


def test_bot_token_reaches_sentry_nowhere_after_bot_api_failure(
    captured_sentry_events: list[Event],
) -> None:
    """Отказ Bot API (гость заблокировал бота — 403) — рутина. Адрес с токеном
    строит настоящий клиент, а исключение отказа его не несёт — закрыто у
    источника (#485): в событии остаются метод, код и описание Telegram."""
    bot_token, secret = _bot_token()

    def blocked_by_user(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            403, json={"ok": False, "description": "Forbidden: bot was blocked by the user"}
        )

    sender = HttpxTelegramSender(
        bot_token, "https://api.telegram.org", transport=httpx.MockTransport(blocked_by_user)
    )
    with pytest.raises(TelegramApiError) as raised:
        asyncio.run(sender.send_message("12345", "hello"))
    _log_failure_like_the_worker(raised.value)

    assert captured_sentry_events, "ERROR-лог обязан породить событие"
    for event in captured_sentry_events:
        dumped = json.dumps(event, default=str)
        assert secret not in dumped, "токен бота утёк в событие Sentry"
        assert "Bot API sendMessage: HTTP 403" in dumped, "диагноз обязан остаться в событии"


def test_raw_httpx_error_with_bot_token_is_masked_in_sentry(
    captured_sentry_events: list[Event],
) -> None:
    """Страховка (#433): следующий отправитель, позвавший `raise_for_status()`
    мимо `raise_for_telegram_status`, снова понесёт адрес с токеном в тексте
    `HTTPStatusError` — маска `before_send` обязана его срезать."""
    bot_token, secret = _bot_token()
    request = httpx.Request("POST", f"https://api.telegram.org/bot{bot_token}/sendMessage")
    with pytest.raises(httpx.HTTPStatusError) as raised:
        httpx.Response(403, request=request).raise_for_status()
    assert secret in str(raised.value), "проба: исключение httpx обязано нести токен"
    _log_failure_like_the_worker(raised.value)

    assert captured_sentry_events, "ERROR-лог обязан породить событие"
    for event in captured_sentry_events:
        dumped = json.dumps(event, default=str)
        assert secret not in dumped, "токен бота утёк в событие Sentry"
        assert "/bot***/sendMessage" in dumped, "маска обязана оставить метод Bot API"


def _exceptions(event: Event) -> list[tuple[str, str]]:
    """Исключения события: тип и текст — то, чего не было у ERROR фоновых задач (#411)."""
    values = event.get("exception", {}).get("values", [])
    return [(value.get("type", ""), value.get("value", "")) for value in values]


def test_error_log_with_exc_info_carries_exception(
    captured_sentry_events: list[Event],
) -> None:
    """#411: `logger.error(..., exc_info=True)` — форма всех `except` фоновых задач —
    даёт событие с исключением, как `logger.exception` HTTP-пути. До правки
    `exc_info` оставался в словаре structlog, и событие приходило без причины."""
    configure_logging()
    logger = get_logger(module="tests.test_sentry")
    try:
        raise RuntimeError("retention boom")
    except RuntimeError:
        logger.error("guest_text_retention_failed", exc_info=True)
    sentry_sdk.get_client().flush()

    assert [_exceptions(event) for event in captured_sentry_events] == [
        [("RuntimeError", "retention boom")]
    ]


async def test_worker_outage_sends_one_event_per_entry_with_its_cause(
    captured_sentry_events: list[Event], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#411: БД недоступна — итерация падает раз в период опроса, а событие Sentry
    одно на вход в сбой (квота проекта общая со staging), и в нём причина.
    Сбой кончился и начался снова — новое событие."""
    configure_logging()
    database_down = True
    calls = 0

    async def delivery(*args: object, **kwargs: object) -> int:
        nonlocal calls
        calls += 1
        if database_down:
            raise RuntimeError("db is down")
        return 0

    async def run_until(target: int) -> None:
        for _ in range(200):
            if calls >= target:
                return
            await asyncio.sleep(0)
        raise AssertionError(f"полоса сделала {calls} итераций из {target}")

    monkeypatch.setattr("hospitality.worker.deliver_pending_events", delivery)
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "1e-6")
    get_settings.cache_clear()
    lane = asyncio.create_task(run_slow_lane())
    try:
        await run_until(5)
        sentry_sdk.get_client().flush()
        assert [_exceptions(event) for event in captured_sentry_events] == [
            [("RuntimeError", "db is down")]
        ]
        database_down = False
        await run_until(calls + 2)
        database_down = True
        await run_until(calls + 3)
    finally:
        lane.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await lane
        get_settings.cache_clear()
    sentry_sdk.get_client().flush()
    assert len(captured_sentry_events) == 2
