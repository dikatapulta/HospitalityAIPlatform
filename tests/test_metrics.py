"""Task 0018: метрики Prometheus-формата (FOUNDATION §10.7).

RED-метрики пишет CorrelationIdMiddleware, глубину outbox `/metrics` считает
в момент scrape. Счётчики глобальны на процесс (реестр prometheus_client),
поэтому тесты сравнивают приращения, а не абсолютные значения.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterator
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import event, select

from hospitality.ai.gateway.api import refresh_budget_metrics
from hospitality.app import create_app
from hospitality.channels.common.retention import refresh_guest_text_age_metrics
from hospitality.platform.events import CanaryCreated
from hospitality.platform.models import Tenant
from hospitality.shared import metrics
from hospitality.shared.db import get_engine, platform_session_scope, session_scope, utc_now
from hospitality.shared.events import OutboxEvent, publish
from hospitality.shared.heartbeat import WorkerHeartbeat
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal.unclaimed_watch import refresh_forgotten_request_metrics
from hospitality.tools.alerter_probe import probe_application

REQUESTS_TOTAL = "http_requests_total"
DURATION_COUNT = "http_request_duration_seconds_count"


def _sample(name: str, labels: dict[str, str] | None = None) -> float:
    value = REGISTRY.get_sample_value(name, labels or {})
    return value if value is not None else 0.0


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


@pytest.fixture(autouse=True)
def _fresh_scrape_window() -> Iterator[None]:
    """Обновление из БД — раз в 15 с на процесс (#487): scrape соседнего теста
    не должен делать этот scrape «повторным». Без monkeypatch: его откат после
    `canonical_database` заставил бы удалять временную БД изнутри неё самой."""
    metrics._last_database_refresh = None
    yield
    metrics._last_database_refresh = None


def test_metrics_endpoint_serves_prometheus_text_with_red_labels(client: TestClient) -> None:
    labels = {"method": "GET", "route": "/health/live", "status": "2xx"}
    duration_labels = {"method": "GET", "route": "/health/live"}
    requests_before = _sample(REQUESTS_TOTAL, labels)
    duration_before = _sample(DURATION_COUNT, duration_labels)

    assert client.get("/health/live").status_code == 200
    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert REQUESTS_TOTAL in response.text
    assert _sample(REQUESTS_TOTAL, labels) == requests_before + 1
    assert _sample(DURATION_COUNT, duration_labels) == duration_before + 1


def test_route_label_is_template_not_raw_path(client: TestClient) -> None:
    """Лейбл route — шаблон маршрута: сырой путь (UUID) взорвал бы кардинальность."""
    request_id = uuid.uuid4()
    template_labels = {
        "method": "GET",
        "route": "/api/v1/requests/{request_id}",
        "status": "4xx",  # без сервисного токена канонический эндпоинт отдаёт 401
    }
    before = _sample(REQUESTS_TOTAL, template_labels)

    assert client.get(f"/api/v1/requests/{request_id}").status_code == 401

    assert _sample(REQUESTS_TOTAL, template_labels) == before + 1
    raw_path_labels = dict(template_labels, route=f"/api/v1/requests/{request_id}")
    assert REGISTRY.get_sample_value(REQUESTS_TOTAL, raw_path_labels) is None


def test_unmatched_requests_collapse_to_single_label(client: TestClient) -> None:
    """404 сканеров по случайным путям не плодят временные ряды (unmatched)."""
    labels = {"method": "GET", "route": metrics.UNMATCHED_ROUTE, "status": "4xx"}
    before = _sample(REQUESTS_TOTAL, labels)

    for _ in range(2):
        assert client.get(f"/no/such/route-{uuid.uuid4().hex}").status_code == 404

    assert _sample(REQUESTS_TOTAL, labels) == before + 2


async def test_outbox_depth_reflects_pending_events(canonical_database: None) -> None:
    async with platform_session_scope() as session:
        tenant = Tenant(slug="hotel-metrics", name="Hotel Metrics")
        session.add(tenant)
        await session.flush()
        tenant_id = tenant.id

    with tenant_context(tenant_id):
        async with session_scope() as session:
            await publish(session, CanaryCreated(canary_id=uuid.uuid4(), note="metrics"))

    await metrics._refresh_outbox_depth()

    assert _sample("outbox_pending_events") >= 1


async def test_dead_lettered_events_leave_the_queue_gauge(canonical_database: None) -> None:
    """Issue #133: похороненное событие считается отдельной метрикой и уходит из
    глубины очереди — иначе `outbox_pending_events` не вернулась бы к нулю никогда
    и перестала быть сигналом «воркер не успевает»."""
    async with platform_session_scope() as session:
        tenant = Tenant(slug="hotel-dead-metrics", name="Hotel Dead Metrics")
        session.add(tenant)
        await session.flush()
        tenant_id = tenant.id

    with tenant_context(tenant_id):
        async with session_scope() as session:
            await publish(session, CanaryCreated(canary_id=uuid.uuid4(), note="buried"))

    await metrics._refresh_outbox_depth()
    pending_before = _sample("outbox_pending_events")
    dead_before = _sample("outbox_dead_letter_events")

    async with platform_session_scope() as session:
        row = (
            await session.execute(select(OutboxEvent).where(OutboxEvent.tenant_id == tenant_id))
        ).scalar_one()
        row.dead_lettered_at = utc_now()

    await metrics._refresh_outbox_depth()

    assert _sample("outbox_pending_events") == pending_before - 1
    assert _sample("outbox_dead_letter_events") == dead_before + 1


async def test_outbox_depth_queries_are_bounded_by_where(canonical_database: None) -> None:
    """#257: `count(*) FILTER` без `WHERE` проходит outbox целиком на каждый
    scrape, а таблица держит месяц событий отеля. Каждый запрос к ней обязан
    ограничиваться `WHERE` — тогда Postgres берёт индекс и трогает единицы строк."""
    statements: list[str] = []

    def record_statement(*args: object) -> None:
        statements.append(str(args[2]))

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        await metrics._refresh_outbox_depth()
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)

    outbox_queries = [s for s in statements if "FROM outbox_events" in s]
    assert len(outbox_queries) == 2
    for statement in outbox_queries:
        assert "WHERE" in statement and "FILTER" not in statement


async def test_outbox_depth_is_nan_when_database_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Недоступная БД не роняет /metrics: алертер обязан продолжать читать 5xx."""

    def broken_session_scope() -> None:
        raise RuntimeError("database is down")

    monkeypatch.setattr(metrics, "platform_session_scope", broken_session_scope)

    await metrics._refresh_outbox_depth()

    value = REGISTRY.get_sample_value("outbox_pending_events")
    assert value is not None and math.isnan(value)


def test_metrics_endpoint_survives_database_outage(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_session_scope() -> None:
        raise RuntimeError("database is down")

    monkeypatch.setattr(metrics, "platform_session_scope", broken_session_scope)

    response = client.get("/metrics")

    assert response.status_code == 200
    assert REQUESTS_TOTAL in response.text


def _without_correlation_id(body: dict[str, dict[str, str]]) -> dict[str, str]:
    return {key: value for key, value in body["error"].items() if key != "correlation_id"}


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("CF-Connecting-IP", "203.0.113.9"),
        ("X-Forwarded-For", "203.0.113.9"),
        ("Forwarded", "for=203.0.113.9"),
    ],
)
def test_metrics_through_proxy_is_not_found(client: TestClient, header: str, value: str) -> None:
    """#1447: запрос через туннель получает 404 — тот же, что у несуществующего пути."""
    response = client.get("/metrics", headers={header: value})
    unknown = client.get(f"/no/such/route-{uuid.uuid4().hex}")

    assert response.status_code == 404
    assert REQUESTS_TOTAL not in response.text
    assert _without_correlation_id(response.json()) == _without_correlation_id(unknown.json())


def test_alerter_probe_still_reads_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1447: алертер ходит по docker-сети без заголовков прокси — /metrics ему отвечает.

    Тот же `probe_application` и тот же `httpx.Client`, что в контейнере алертера:
    запрос несёт ровно его заголовки, приложение отвечает через TestClient. Метрики
    из БД выключены, ошибка `/health/ready` — статусом, а не исключением: опрос
    проверяет только путь `/metrics`, не данные."""

    def broken_session_scope() -> None:
        raise RuntimeError("database is down")

    monkeypatch.setattr(metrics, "platform_session_scope", broken_session_scope)
    app_client = TestClient(create_app(), raise_server_exceptions=False)

    def forward(request: httpx.Request) -> httpx.Response:
        answer = app_client.request(request.method, str(request.url), headers=request.headers)
        return httpx.Response(answer.status_code, content=answer.content)

    with httpx.Client(transport=httpx.MockTransport(forward)) as client:
        probe = probe_application(
            client, "http://app:8000", backup=None, disk=None, offsite=None, raid=None
        )

    assert probe.metrics_ok, probe.metrics_detail


async def test_worker_heartbeat_age_gauge_reflects_stored_beat(
    canonical_database: None,
) -> None:
    """Issue #136: возраст пульса воркера виден снаружи метрикой — читать его
    напрямую из БД алертеру нечем (у него нет ни доступа к ней, ни права его иметь)."""
    async with platform_session_scope() as session:
        row = (await session.execute(select(WorkerHeartbeat))).scalar_one()
        row.beat_at = utc_now() - timedelta(minutes=9)

    await metrics._refresh_worker_heartbeat_age()

    assert 9 * 60 <= _sample("worker_heartbeat_age_seconds") < 10 * 60


def test_create_app_wires_llm_budget_refresher() -> None:
    """Issue #103: расход тенанта считает ai/gateway (kernel его таблицу не
    видит, R-5), а подключает composition root. Без этой строки метрики бюджета
    просто не появлялись бы в выдаче, и алертер молчал бы вечно."""
    create_app()

    assert metrics._scrape_refreshers["llm_daily_budget"] is refresh_budget_metrics


def test_create_app_wires_guest_text_age_refresher() -> None:
    """Issue #410: возраст старейшего текста гостя считает ретеншн (`messages` —
    в композиционном слое), подключает composition root. Без этой строки
    метрики в выдаче нет, и ERR-OPS-017 молчал бы вечно."""
    create_app()

    assert metrics._scrape_refreshers["guest_text_oldest_age"] is refresh_guest_text_age_metrics


def test_create_app_wires_forgotten_requests_refresher() -> None:
    """Issue #1050, ERR-OPS-025: забытые заявки считает кабинет (сроки служб — в конфиге
    тенанта), подключает composition root. Без строки метрики нет, и линия молчит."""
    create_app()

    assert metrics._scrape_refreshers["forgotten_requests"] is refresh_forgotten_request_metrics


def test_metrics_endpoint_runs_refreshers_and_survives_broken_one(
    client: TestClient,
) -> None:
    """Обновляторы зовутся на scrape, а падение одного не роняет выдачу:
    алертер обязан продолжать читать остальные метрики."""
    called: list[str] = []

    async def working() -> None:
        called.append("working")

    async def broken() -> None:
        raise RuntimeError("refresher is broken")

    metrics.register_scrape_refresher("test_broken", broken)
    metrics.register_scrape_refresher("test_working", working)
    try:
        response = client.get("/metrics")
    finally:
        metrics._scrape_refreshers.pop("test_broken")
        metrics._scrape_refreshers.pop("test_working")

    assert response.status_code == 200 and REQUESTS_TOTAL in response.text
    assert called == ["working"]


async def test_worker_heartbeat_age_is_nan_when_database_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NaN — «не знаю»: алертер на нём молчит, а недоступную БД уже покрывает
    ERR-OPS-001. Ноль здесь означал бы «воркер только что отметился» — ложь."""

    async def broken_read(name: str = "events-worker") -> float | None:
        raise RuntimeError("database is down")

    monkeypatch.setattr(metrics, "read_heartbeat_age_seconds", broken_read)

    await metrics._refresh_worker_heartbeat_age()

    value = REGISTRY.get_sample_value("worker_heartbeat_age_seconds")
    assert value is not None and math.isnan(value)


async def test_repeated_scrapes_query_database_once_per_window(
    canonical_database: None,
) -> None:
    """#487: `/metrics` был открыт снаружи, а порция обновления — по нескольку
    запросов к БД на тенанта (число — докстринг `_refresh_from_database`).
    В окне 15 с повторный scrape её не повторяет, сколько бы их ни пришло;
    после окна — повторяет."""
    statements: list[str] = []

    def record_statement(*args: object) -> None:
        statements.append(str(args[2]))

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        await metrics._refresh_from_database()
        first_scrape = len(statements)
        for _ in range(5):
            await metrics._refresh_from_database()
        repeated_scrapes = len(statements) - first_scrape
        last_refresh = metrics._last_database_refresh
        assert last_refresh is not None
        metrics._last_database_refresh = last_refresh - metrics._SCRAPE_REFRESH_SECONDS
        await metrics._refresh_from_database()
        after_window = len(statements) - first_scrape - repeated_scrapes
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)

    assert first_scrape > 0
    assert repeated_scrapes == 0
    assert after_window > 0
