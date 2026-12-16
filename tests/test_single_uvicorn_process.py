"""Приложение — один процесс uvicorn в контейнере (issue #53, spec 0018 §2).

Реестр Prometheus живёт в памяти процесса. При `--workers 2` `/metrics` отдаёт
счётчики случайного воркера: алертер видит около половины 5xx (ERR-OPS-002 может
не сработать), расход LLM занижен. Второй воркер возвращается только вместе с
multiprocess-реестром — до тех пор его не должно быть ни в образе, ни в compose,
ни в переменной `WEB_CONCURRENCY`, которую uvicorn читает вместо `--workers`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parent.parent
_COMPOSE_FILES = ("ops/docker-compose.yml", "ops/deploy/docker-compose.staging.yml")
_ENV_EXAMPLES = (".env.example", "ops/deploy/.env.staging.example")
_WHY = "реестр метрик на процесс: второй воркер — только с multiprocess-реестром (#53)"


def _uvicorn_commands() -> list[tuple[str, list[str]]]:
    """Все команды uvicorn: CMD целей Dockerfile и `command:` сервисов обоих compose."""
    commands: list[tuple[str, list[str]]] = []
    dockerfile = (_ROOT / "ops/Dockerfile").read_text(encoding="utf-8")
    for line in re.findall(r"^CMD (\[.*\])$", dockerfile, flags=re.MULTILINE):
        commands.append(("ops/Dockerfile", json.loads(line)))
    for compose_file in _COMPOSE_FILES:
        services: dict[str, dict[str, Any]] = yaml.safe_load(
            (_ROOT / compose_file).read_text(encoding="utf-8")
        )["services"]
        for name, service in services.items():
            command = service.get("command")
            if isinstance(command, list):
                commands.append((f"{compose_file}:{name}", [str(part) for part in command]))
    return [(where, command) for where, command in commands if "uvicorn" in command]


def test_uvicorn_commands_are_found() -> None:
    places = {where for where, _ in _uvicorn_commands()}

    assert "ops/Dockerfile" in places
    assert "ops/deploy/docker-compose.staging.yml:app" in places


@pytest.mark.parametrize(("where", "command"), _uvicorn_commands())
def test_uvicorn_runs_one_process(where: str, command: list[str]) -> None:
    assert not any(part.startswith("--workers") for part in command), f"{where}: {_WHY}"


@pytest.mark.parametrize("path", _COMPOSE_FILES + _ENV_EXAMPLES + ("ops/Dockerfile",))
def test_web_concurrency_is_not_set(path: str) -> None:
    assert "WEB_CONCURRENCY" not in (_ROOT / path).read_text(encoding="utf-8"), f"{path}: {_WHY}"
