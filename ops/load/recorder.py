"""Запись каждого запроса нагрузочного прогона (#1753): время ответа, код, минута прогона."""

from __future__ import annotations

import statistics
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import httpx

HOTEL_IP = "203.0.113.10"  # общий адрес Wi-Fi отеля (TEST-NET-3): сотрудники и гости в сети отеля


@dataclass
class Recorder:
    """Каждый запрос: имя сценария, код (0 — сеть или таймаут), время ответа, минута прогона."""

    started: float = field(default_factory=time.monotonic)
    rows: dict[str, list[tuple[int, float, int]]] = field(default_factory=lambda: defaultdict(list))
    failures: Counter[str] = field(default_factory=Counter)

    def minute(self) -> int:
        return int((time.monotonic() - self.started) // 60)

    def add(self, name: str, status: int, seconds: float) -> None:
        self.rows[name].append((status, seconds, self.minute()))

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, rows in sorted(self.rows.items()):
            times = sorted(seconds for _, seconds, _ in rows)
            out[name] = {
                "count": len(rows),
                "p50": round(statistics.median(times), 3),
                "p95": round(times[int(0.95 * (len(times) - 1))], 3),
                "max": round(times[-1], 3),
                "statuses": dict(Counter(str(status) for status, _, _ in rows)),
            }
        return out

    def per_minute(self) -> dict[str, dict[str, Any]]:
        """p95 и ошибки по минутам: рост к концу прогона — утечка или очередь."""
        out: dict[str, dict[str, Any]] = {}
        for name, rows in sorted(self.rows.items()):
            buckets: dict[int, list[tuple[int, float]]] = defaultdict(list)
            for status, seconds, minute in rows:
                buckets[minute].append((status, seconds))
            out[name] = {
                str(minute): {
                    "n": len(items),
                    "p95": round(sorted(s for _, s in items)[int(0.95 * (len(items) - 1))], 3),
                    "bad": sum(1 for status, _ in items if status == 0 or status >= 500),
                }
                for minute, items in sorted(buckets.items())
            }
        return out


class Http:
    """Один пул соединений на весь клиент; cookie каждого «телефона» — своим заголовком."""

    def __init__(self, base_url: str, recorder: Recorder) -> None:
        self.base_url = base_url
        self.recorder = recorder
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(60.0),
            limits=httpx.Limits(max_connections=800, max_keepalive_connections=400),
            follow_redirects=False,
        )

    async def call(
        self,
        name: str,
        method: str,
        path: str,
        *,
        ip: str,
        cookie: str = "",
        staff: bool = False,
        **kwargs: Any,
    ) -> httpx.Response | None:
        headers: dict[str, str] = {"CF-Connecting-IP": ip}
        if cookie:
            headers["Cookie"] = cookie
        if staff:  # кабинет сверяет Origin с Host (CSRF, staff_portal/browser.py)
            headers["Origin"] = self.base_url
        started = time.monotonic()
        try:
            response = await self._client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as error:
            self.recorder.add(name, 0, time.monotonic() - started)
            self.recorder.failures[f"{name}: {type(error).__name__}"] += 1
            return None
        self.recorder.add(name, response.status_code, time.monotonic() - started)
        if response.status_code >= 500 or response.status_code == 429:
            self.recorder.failures[f"{name}: {response.status_code} {response.text[:120]}"] += 1
        return response

    async def close(self) -> None:
        await self._client.aclose()


def cookie_header(response: httpx.Response) -> str:
    """Cookie ответа — заголовком: у них `Secure`, и банка httpx по http их не шлёт."""
    pairs = [value.split(";", 1)[0] for value in response.headers.get_list("set-cookie")]
    return "; ".join(dict.fromkeys(pairs))
