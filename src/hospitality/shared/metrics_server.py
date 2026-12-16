"""Свой адрес метрик у процесса-воркера (issue #53, spec 0018 §2).

Реестр Prometheus живёт в памяти процесса. Воркер — другой процесс в другом
контейнере, и всё, что растёт в нём (сводка дня, дожим ответов в Telegram, вызовы
модели из подписчиков), `/metrics` приложения не видит. Поэтому воркер отдаёт свои
счётчики сам: `start_worker_metrics_server()` поднимает HTTP-сервер в фоновом потоке
на `WORKER_METRICS_PORT` внутри docker-сети. Склеивать выдачу двух процессов в одну
не стали: `/metrics` приложения зависел бы от живости воркера, а это адрес алертера.

Снимки из БД (все Gauge из `metrics.py` — outbox, пульс, расход и отказы LLM…)
выставляет только обработчик `/metrics` приложения. В воркере их не выставляет
никто, и наружу ушли бы нули — «пульс воркера 0 с» там, где правды нет. Поэтому
в выдаче воркера gauge'ей платформы нет; метрики процесса (`process_*`, `python_*`)
есть — они честные в любом процессе.

Двери две, как у `/metrics` приложения (#1447): наружу порт не открыт, а запрос со
следом прокси (`clientip.PROXY_HEADERS`) получает 404 — на случай туннеля, который
однажды поведут сюда.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from wsgiref.simple_server import WSGIRequestHandler, make_server
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

from prometheus_client import REGISTRY, CollectorRegistry, make_wsgi_app
from prometheus_client.exposition import ThreadingWSGIServer
from prometheus_client.metrics_core import Metric

from hospitality.shared.clientip import PROXY_HEADERS
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

WORKER_METRICS_PORT = 9100
# Все адреса контейнера: соседи по docker-сети (алертер, человек через `exec`) ходят
# по сети, а наружу порт не открыт — у сервиса worker в compose нет `ports`.
WORKER_METRICS_ADDR = "0.0.0.0"  # noqa: S104 — граница — docker-сеть, см. выше

# Gauge'и процесса из стандартных коллекторов prometheus_client — правда в любом процессе.
_PROCESS_GAUGE_PREFIXES = ("process_", "python_")

# Заголовок `CF-Connecting-IP` в WSGI — ключ `HTTP_CF_CONNECTING_IP` (PEP 3333).
_PROXY_ENVIRON_KEYS = tuple("HTTP_" + name.upper().replace("-", "_") for name in PROXY_HEADERS)


class WorkerMetricsCollector:
    """Метрики процесса без снимков из БД: счётчики, гистограммы, `process_*`, `python_*`."""

    def collect(self) -> Iterable[Metric]:
        for family in REGISTRY.collect():
            if family.type == "gauge" and not family.name.startswith(_PROCESS_GAUGE_PREFIXES):
                continue
            yield family


def build_worker_metrics_app() -> WSGIApplication:
    """WSGI-приложение выдачи воркера: 404 на запрос через прокси, иначе — метрики."""
    registry = CollectorRegistry(auto_describe=False)
    registry.register(WorkerMetricsCollector())
    metrics_app = make_wsgi_app(registry)

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        if any(key in environ for key in _PROXY_ENVIRON_KEYS):
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"Not Found"]
        result: Iterable[bytes] = metrics_app(environ, start_response)
        return result

    return app


class _QuietHandler(WSGIRequestHandler):
    """Без журнала доступа stdlib: он пишет мимо JSON-логов (§10.1) раз в каждый опрос."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — имя из stdlib
        return


def start_worker_metrics_server(
    port: int = WORKER_METRICS_PORT, addr: str = WORKER_METRICS_ADDR
) -> ThreadingWSGIServer | None:
    """Поднять адрес метрик воркера в фоновом потоке; занятый порт — WARNING, а не отказ.

    Метрики — диагностика: воркер, не поднявший адрес, обязан доставлять события
    дальше, как `/metrics` приложения живёт при мёртвой БД.
    """
    try:
        server = make_server(
            addr,
            port,
            build_worker_metrics_app(),
            server_class=ThreadingWSGIServer,
            handler_class=_QuietHandler,
        )
    except OSError:
        logger.warning("worker_metrics_server_failed", port=port, exc_info=True)
        return None
    thread = threading.Thread(target=server.serve_forever, name="worker-metrics", daemon=True)
    thread.start()
    logger.info("worker_metrics_server_started", port=server.server_port)
    return server
