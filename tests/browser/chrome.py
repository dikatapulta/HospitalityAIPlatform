"""Headless Chrome для тестов страниц в браузере (#1751): DevTools Protocol через канал.

Без Playwright и без пакетов: Chrome запускается с `--remote-debugging-pipe`, команды
идут JSON-строками через дескрипторы 3 и 4 (так протокол говорит в канале), ответы и
события читаются оттуда же. Вкладка — телефон 390×844: касания, мобильная раскладка.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

_MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")


def find_chrome() -> str | None:
    """Chrome из `CHROME_PATH`, из PATH (раннер CI) или из «Программ» Mac."""
    explicit = os.environ.get("CHROME_PATH")
    if explicit:
        return explicit
    for name in _NAMES:
        found = shutil.which(name)
        if found:
            return found
    return _MAC_CHROME if Path(_MAC_CHROME).exists() else None


class Chrome:
    """Один процесс Chrome на прогон; вкладки — `tab()`."""

    def __init__(self, path: str) -> None:
        self._profile = tempfile.TemporaryDirectory(prefix="necturn-browser-test-")
        # Вывод Chrome — в файл: умер Chrome — его последние строки идут в текст ошибки.
        self._log_path = Path(self._profile.name) / "chrome.log"
        self._log = self._log_path.open("wb")
        to_chrome, self._out = os.pipe()
        self._in, from_chrome = os.pipe()
        # Канал протокола — дескрипторы 3 и 4 процесса Chrome; переставляет их bash.
        # Не /bin/sh: dash раннера CI не понимает номер дескриптора больше 9 («Bad fd number»).
        script = f'exec "$0" "$@" 3<&{to_chrome} 4>&{from_chrome}'
        args = [
            "--headless=new",
            "--remote-debugging-pipe",
            f"--user-data-dir={self._profile.name}",
            "--no-first-run",
            "--no-default-browser-check",
            "--hide-scrollbars",
            "--mute-audio",
            "--no-sandbox",
            "about:blank",
        ]
        self._proc = subprocess.Popen(  # noqa: S603 — свой Chrome и свои флаги
            ["bash", "-c", script, path, *args],
            pass_fds=(to_chrome, from_chrome),
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )
        os.close(to_chrome)
        os.close(from_chrome)
        self._buffer = b""
        self._next_id = 0
        self.events: list[dict[str, Any]] = []

    def send(
        self, method: str, params: dict[str, Any] | None = None, session: str | None = None
    ) -> Any:
        self._next_id += 1
        message: dict[str, Any] = {"id": self._next_id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        try:
            os.write(self._out, json.dumps(message).encode() + b"\0")
        except BrokenPipeError as exc:
            raise RuntimeError(f"Chrome закрыл канал протокола{self.last_words()}") from exc
        while True:
            reply = self._read(30.0)
            if reply is None:
                raise TimeoutError(f"Chrome не ответил на {method}")
            if reply.get("id") == self._next_id:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply.get("result", {})
            self.events.append(reply)

    def pump(self, seconds: float) -> None:
        """Принять события, что пришли за `seconds`."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            event = self._read(left)
            if event is not None:
                self.events.append(event)

    def _read(self, timeout: float) -> dict[str, Any] | None:
        end = time.monotonic() + timeout
        while b"\0" not in self._buffer:
            left = end - time.monotonic()
            if left <= 0 or not select.select([self._in], [], [], left)[0]:
                return None
            chunk = os.read(self._in, 1 << 16)
            if not chunk:
                raise RuntimeError(f"Chrome закрыл канал протокола{self.last_words()}")
            self._buffer += chunk
        line, self._buffer = self._buffer.split(b"\0", 1)
        result: dict[str, Any] = json.loads(line)
        return result

    def last_words(self) -> str:
        """Код выхода и хвост вывода Chrome — для текста ошибки."""
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._proc.wait(timeout=2)
        self._log.flush()
        tail = self._log_path.read_bytes()[-4000:].decode(errors="replace")
        return f" (код выхода {self._proc.returncode}); вывод Chrome:\n{tail}"

    def tab(self) -> Tab:
        target = self.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        session = self.send("Target.attachToTarget", {"targetId": target, "flatten": True})
        return Tab(self, target, session["sessionId"])

    def close(self) -> None:
        with contextlib.suppress(OSError, RuntimeError, TimeoutError):
            self.send("Browser.close")
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        os.close(self._out)
        os.close(self._in)
        self._log.close()
        self._profile.cleanup()


class Tab:
    """Вкладка-телефон: открыть адрес, выполнить JS, нажать пальцем."""

    WIDTH, HEIGHT = 390, 844

    def __init__(self, chrome: Chrome, target: str, session: str) -> None:
        self._chrome, self._target, self._session = chrome, target, session
        for domain in ("Page", "Runtime"):
            self.send(f"{domain}.enable")
        self.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": self.WIDTH, "height": self.HEIGHT, "deviceScaleFactor": 1, "mobile": True},
        )
        self.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})

    def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        return self._chrome.send(method, params, self._session)

    def init_script(self, source: str) -> None:
        """JS, который выполнится до скриптов каждой следующей страницы вкладки."""
        self.send("Page.addScriptToEvaluateOnNewDocument", {"source": source})

    def forget(self, origin: str) -> None:
        """Как новый телефон: у адреса `origin` ни cookie, ни хранилища страниц."""
        self.send("Storage.clearDataForOrigin", {"origin": origin, "storageTypes": "all"})

    def goto(self, url: str) -> None:
        self.send("Page.navigate", {"url": url})
        self.wait("document.readyState === 'complete'")

    def eval(self, expression: str) -> Any:
        reply = self.send(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True},
        )
        if "exceptionDetails" in reply:
            raise AssertionError(f"JS упал: {reply['exceptionDetails']} — {expression[:200]}")
        return reply["result"].get("value")

    def wait(self, expression: str, timeout: float = 10.0) -> Any:
        """Ждать, пока выражение станет истинным; вернуть его значение."""
        end = time.monotonic() + timeout
        while True:
            try:
                value = self.eval(expression)
            except RuntimeError:
                # Страница уходит на новый адрес: старого документа уже нет, нового ещё нет.
                if time.monotonic() > end:
                    raise
                self._chrome.pump(0.05)
                continue
            # Узел DOM приходит пустым объектом `{}` — он тоже «есть».
            if value is not None and value is not False and value not in (0, ""):
                return value
            if time.monotonic() > end:
                raise AssertionError(f"не дождался за {timeout} с: {expression}")
            self._chrome.pump(0.05)

    def sleep(self, seconds: float) -> None:
        """Подождать, принимая события вкладки (канал не переполняется)."""
        self._chrome.pump(seconds)

    def tap(self, selector: str, times: int = 1) -> None:
        """Касание пальцем по центру элемента (как телефон, не клик мышью); `times=2` — двойное.

        Касание ждёт, как палец гостя: элемент стоит на месте два кадра подряд (появление
        с анимацией закончилось) и в его центре — он сам, а не то, что его накрыло. Прокрутка —
        к середине экрана: у нижнего края элемент закрывает панель разделов кабинета.
        """
        box = self.wait(
            f"""(async () => {{ const node = document.querySelector({json.dumps(selector)});
            if (!node) return null; node.scrollIntoView({{block: "center", inline: "nearest"}});
            const frame = () => new Promise((done) => requestAnimationFrame(() => done()));
            const box = () => {{ const r = node.getBoundingClientRect();
              return r.width ? [r.left, r.top, r.width, r.height].join() : ""; }};
            const before = box(); await frame(); await frame();
            if (!before || box() !== before) return null;
            const r = node.getBoundingClientRect();
            const x = r.left + r.width / 2, y = r.top + r.height / 2;
            const hit = document.elementFromPoint(x, y);
            return hit && node.contains(hit) ? {{x, y}} : null; }})()"""
        )
        point = {"x": box["x"], "y": box["y"]}
        for _ in range(times):
            self.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [point]})
            self.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

    def type(self, selector: str, text: str) -> None:
        self.eval(f"document.querySelector({json.dumps(selector)}).focus()")
        self.send("Input.insertText", {"text": text})

    def upload(self, selector: str, path: str) -> None:
        """Файл в поле выбора файла — как выбранный гостем: поле шлёт `change`."""
        node = self.send(
            "Runtime.evaluate", {"expression": f"document.querySelector({json.dumps(selector)})"}
        )["result"]["objectId"]
        self.send("DOM.setFileInputFiles", {"files": [path], "objectId": node})

    def close(self) -> None:
        self._chrome.send("Target.closeTarget", {"targetId": self._target})
