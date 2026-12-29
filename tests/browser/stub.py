"""Заглушка сервера для тестов в браузере (#1751): настоящие страницы, ответы — из теста.

Страница — HTML её же `page.render()`, со всеми скриптами и стилями; адреса данных
(`…/messages`, `…/menu/data`, `…/table/data`) отвечают тем, что положил тест. Так браузер
исполняет ровно тот JS, что уходит гостю, без базы и без модели. Счётчик запросов — для
проверок «опрос прошёл N раз».
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# Ответ маршрута: (код, тело). Тело-строка — HTML, иначе JSON.
Reply = tuple[int, Any]
Route = Callable[[bytes], Reply]


class Stub:
    """HTTP на 127.0.0.1 со случайным портом; маршрут — «МЕТОД /путь»."""

    def __init__(self) -> None:
        self.routes: dict[str, Route] = {}
        self.hits: Counter[str] = Counter()
        self.delay: dict[str, float] = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                key = f"{self.command} {self.path.split('?', 1)[0]}"
                stub.hits[key] += 1
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                time.sleep(stub.delay.get(key, 0))
                route = stub.routes.get(key)
                status, payload = route(body) if route else (404, {"error": {"code": "STUB"}})
                is_html = isinstance(payload, str)
                text: str = payload if isinstance(payload, str) else json.dumps(payload)
                data = text.encode()
                self.send_response(status)
                self.send_header(
                    "Content-Type", "text/html; charset=utf-8" if is_html else "application/json"
                )
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802 — имя из базового класса
                self._serve()

            def do_POST(self) -> None:  # noqa: N802 — имя из базового класса
                self._serve()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — имя из базового класса
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def route(self, key: str, reply: Route | Reply) -> None:
        """Маршрут: готовый ответ или функция от тела запроса."""
        if callable(reply):
            self.routes[key] = reply
            return
        fixed: Reply = reply
        self.routes[key] = lambda body: fixed

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
