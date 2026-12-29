"""Живое приложение для сквозных путей в браузере (#1751): своя база, демо-отель, модель-заглушка.

База — копия шаблона на `head`, как у DB-тестов (`tests/conftest.py`). Данные — сид
демо-отеля (`tools.seed`: меню с фото, рестораны, службы) и `ops/load/seed_load.py`
(менеджер, сотрудник, заселённые гости с кодами). Приложение — `ops/load/load_app.py`:
боевое `create_app()`, у которого каждый провайдер модели подменён `ops/load/fake_model.py`,
под uvicorn отдельным процессом — браузер ходит в него по HTTP, как телефон гостя.
Платных вызовов нет: годных ключей модели в окружении процессов нет, а промах подмены — ошибка.
Файлы — локальное хранилище во временной папке: фото блюд кладёт сид, отдаёт приложение.
Redis — заведомо пустой порт: лимиты пропускают (как в CI), общий Redis пула окон не мешает.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from hospitality.shared.db import get_engine
from hospitality.shared.tenancy import tenant_context

T = TypeVar("T")
REPO_ROOT = Path(__file__).resolve().parents[2]
# Ключ шифрования файлов только для тестов — тот же, что `TEST_FILE_ENCRYPTION_KEY` conftest.
FILE_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
STARTUP_SECONDS = 60.0


@dataclass
class Live:
    """Запущенное приложение: адрес, отель и вымышленные люди сида."""

    base: str
    slug: str
    tenant_id: uuid.UUID
    staff: list[dict[str, Any]]
    guests: list[dict[str, str]]
    housekeeping_category_id: str
    files: Path  # каталог хранилища файлов приложения

    def check(self, read: Callable[[], Awaitable[T]]) -> T:
        """Прочитать базу приложения каноном модуля — внутри контекста отеля (RLS)."""

        async def run() -> T:
            try:
                with tenant_context(self.tenant_id):
                    return await read()
            finally:
                await get_engine().dispose()

        return asyncio.run(run())


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


def _environment(database: str, files: Path, port: int) -> dict[str, str]:
    keep = ("PATH", "HOME", "LANG", "TMPDIR", "CI", "POSTGRES_HOST", "POSTGRES_PORT",
            "POSTGRES_USER", "POSTGRES_PASSWORD")  # fmt: skip
    env = {name: os.environ[name] for name in keep if name in os.environ}
    env.update(
        {
            "PYTHONPATH": f"{REPO_ROOT}{os.pathsep}{REPO_ROOT / 'src'}",
            "POSTGRES_DB": database,
            "REDIS_PORT": str(_free_port()),
            "FILE_STORAGE_BACKEND": "local",
            "FILE_STORAGE_ROOT": str(files),
            "FILE_ENCRYPTION_KEY": FILE_KEY,
            "VIRUS_SCAN_BACKEND": "fake",
            "STAFF_PUSH_BACKEND": "fake",
            "ENABLE_SERVICE_REQUESTS": "true",
            "ENABLE_GUEST_DOCUMENTS": "true",
            # Кнопкам «Помощника» и «Написать ответ» нужны модель и непустой ключ; ключ —
            # заведомо негодный.
            "LLM_MODEL_STAFF_HELP": "claude-haiku-5-5",
            "LLM_MODEL_REVIEWS": "claude-sonnet-5",
            "ANTHROPIC_API_KEY": "not-a-key",
            "PUBLIC_BASE_URL": f"http://127.0.0.1:{port}",
            "LOG_LEVEL": "WARNING",
            "LOAD_LLM_DELAY_MIN_SECONDS": "0.2",
            "LOAD_LLM_DELAY_MAX_SECONDS": "0.4",
        }
    )
    return env


def _run(env: dict[str, str], *args: str) -> None:
    done = subprocess.run(  # noqa: S603 — свой python и свои модули
        [sys.executable, "-m", *args], cwd=REPO_ROOT, env=env, capture_output=True, text=True
    )
    if done.returncode:
        raise RuntimeError(f"{' '.join(args)}: код {done.returncode}\n{done.stdout}\n{done.stderr}")


def _wait_until_up(url: str, server: subprocess.Popen[bytes], log: Path) -> None:
    end = time.monotonic() + STARTUP_SECONDS
    while time.monotonic() < end:
        if server.poll() is not None:
            raise RuntimeError(f"приложение не встало: {log.read_text(errors='replace')[-4000:]}")
        try:
            with urllib.request.urlopen(url, timeout=2):  # noqa: S310 — свой адрес 127.0.0.1
                return
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    raise RuntimeError(f"приложение не ответило за {STARTUP_SECONDS} с")


@contextmanager
def live_app(database: str) -> Iterator[Live]:
    """Сид в базу `database`, приложение на свободном порту; на выходе — остановить."""
    with tempfile.TemporaryDirectory(prefix="necturn-live-") as folder:
        root = Path(folder)
        port = _free_port()
        env = _environment(database, root / "files", port)
        _run(env, "hospitality.tools.seed")
        people = root / "people.json"
        _run(env, "ops.load.seed_load", "--staff", "2", "--guests", "6", "--out", str(people))
        seed = json.loads(people.read_text(encoding="utf-8"))
        log = root / "app.log"
        with log.open("wb") as out:
            server = subprocess.Popen(  # noqa: S603 — свой python и свои модули
                [sys.executable, "-m", "uvicorn", "ops.load.load_app:app", "--host",
                 "127.0.0.1", "--port", str(port), "--no-access-log"],
                cwd=REPO_ROOT, env=env, stdout=out, stderr=subprocess.STDOUT,
            )  # fmt: skip
        base = f"http://127.0.0.1:{port}"
        try:
            _wait_until_up(f"{base}/g/{seed['slug']}/101", server, log)
            yield Live(
                base=base,
                slug=seed["slug"],
                tenant_id=uuid.UUID(seed["tenant_id"]),
                staff=seed["staff"],
                guests=seed["guests"],
                housekeeping_category_id=seed["housekeeping_category_id"],
                files=root / "files",
            )
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
