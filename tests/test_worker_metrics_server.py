"""Свой адрес метрик воркера (issue #53, spec 0018 §2).

Счётчики, которые растут в процессе воркера, `/metrics` приложения не видит —
реестр Prometheus у каждого процесса свой. Тесты держат три обещания адреса:
счётчики процесса в выдаче есть, снимков из БД (gauge'ей платформы) нет — в воркере
их никто не выставляет, и наружу ушли бы нули, — а запрос через прокси получает 404.
"""

from __future__ import annotations

import socket
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest
from prometheus_client import Gauge

from hospitality.shared import metrics
from hospitality.shared.clientip import PROXY_HEADERS
from hospitality.shared.metrics_server import WorkerMetricsCollector, start_worker_metrics_server

_PLATFORM_GAUGES = sorted(
    family.name
    for value in vars(metrics).values()
    if isinstance(value, Gauge)
    for family in value.describe()
)


@pytest.fixture
def worker_metrics_url() -> Iterator[str]:
    server = start_worker_metrics_server(port=0, addr="127.0.0.1")
    assert server is not None
    try:
        yield f"http://127.0.0.1:{server.server_port}/metrics"
    finally:
        server.shutdown()
        server.server_close()


def _get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def test_platform_gauges_are_known() -> None:
    assert "worker_heartbeat_age_seconds" in _PLATFORM_GAUGES
    assert "outbox_pending_events" in _PLATFORM_GAUGES


def test_worker_metrics_serve_process_counters(worker_metrics_url: str) -> None:
    metrics.record_daily_summary_sent("sent")

    status, body = _get(worker_metrics_url)

    assert status == 200
    assert 'daily_summary_sent_total{outcome="sent"}' in body
    assert "\nprocess_cpu_seconds_total " in body


def test_worker_metrics_hide_database_snapshots(worker_metrics_url: str) -> None:
    # В процессе приложения эти gauge'и выставляет `/metrics`; здесь — нет.
    metrics.outbox_pending_events.set(7)

    _, body = _get(worker_metrics_url)
    names = {family.name for family in WorkerMetricsCollector().collect()}

    assert "outbox_pending_events" not in body
    assert names.isdisjoint(_PLATFORM_GAUGES)
    assert "process_resident_memory_bytes" in names


@pytest.mark.parametrize("header", PROXY_HEADERS)
def test_worker_metrics_refuse_requests_through_proxy(worker_metrics_url: str, header: str) -> None:
    status, body = _get(worker_metrics_url, {header: "203.0.113.9"})

    assert status == 404
    assert "daily_summary_sent_total" not in body


def test_taken_port_leaves_worker_running() -> None:
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()

        server = start_worker_metrics_server(port=occupied.getsockname()[1], addr="127.0.0.1")

    assert server is None
