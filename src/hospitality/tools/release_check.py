"""Проверка сервера после обновления (#1754): каждая включённая функция проверена делом.

Тесты идут в чистом окружении, прогон по эффектам (`docs/runbooks/effects-run.md`) — только
на staging: он пишет в базу демо-отеля. Эта проверка идёт на настройках самого сервера и
отвечает на вопрос «включено в настройках — значит, работает?». Повод — 23.12.2026:
`VIRUS_SCAN_BACKEND=clamav` стоял, а контейнера антивируса не было.

Запуск — сразу после обновления (шаг рунбука `pilot-copy.md`, «Обновить копию») и по
запросу, двумя командами в каталоге контура:

    docker compose -f docker-compose.staging.yml --env-file .env exec app \\
        python -m hospitality.tools.release_check
    docker compose -f docker-compose.staging.yml --env-file .env exec alerter \\
        python -m hospitality.tools.release_check --alerter

Части две, потому что каталог бэкапов и цикл алертера видны только из его контейнера.
Печатает таблицу: ✓, ✗ с причиной и шагом, «выключено». Код возврата: 0 — всё ✓ или
выключено, 1 — есть ✗. Модель — один вызов на каждую заданную модель, у Anthropic —
`max_tokens=1`. Данные отеля не пишет, имён, текстов и секретов не печатает. Часть app ждёт
новый круг воркера — обычно до полуминуты, не дольше полутора (#1898); таблица — в конце.

Что и как проверяется — шапки модулей: `release_check_probes.py` и `release_check_ports.py`
(часть app), `release_check_alerter.py` (часть алертера), `release_check_rules.py`
(противоречия настроек и реестр выключателей, портов и сервисов; его полноту держит
`tests/test_release_check.py`).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from typing import TYPE_CHECKING

import httpx

from hospitality.shared.config import Settings, get_settings
from hospitality.shared.logging import configure_logging
from hospitality.tools.release_check_table import Line, exit_code, fail, guarded, ok, render

if TYPE_CHECKING:
    from hospitality.tools.release_check_probes import ProviderFor

_APP_TITLE = "Проверка сервера после обновления — часть app (вторая — --alerter в alerter)"
_ALERTER_TITLE = "Проверка сервера после обновления — часть алертера"


async def run_app_checks(
    settings: Settings,
    *,
    provider_for: ProviderFor | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[Line]:
    """Часть app: `provider_for` и `transport` подменяют только тесты."""
    # Импорт здесь, а не в шапке модуля: часть --alerter идёт в контейнере с пределом
    # памяти 256 МБ, и приложение целиком ей не нужно.
    from hospitality.ai.gateway import api as gateway
    from hospitality.integrations.file_storage import build_file_storage
    from hospitality.integrations.virus_scan import build_virus_scanner
    from hospitality.shared.ports.file_storage import set_file_storage
    from hospitality.shared.ports.virus_scan import set_virus_scanner
    from hospitality.tools import release_check_ports as ports
    from hospitality.tools import release_check_probes as probes
    from hospitality.tools.release_check_rules import (
        PORT_LINES,
        settings_contradictions,
        tenant_contradictions,
        tenant_switched_off,
    )

    storage = build_file_storage(settings)
    scanner = build_virus_scanner(settings)
    # Как у composition root: `read_file` строки шифрования берёт адаптер процесса.
    set_file_storage(storage)
    set_virus_scanner(scanner)
    # Круг воркера ждём, пока идут остальные строки: проверка длиннее только на остаток.
    worker = asyncio.create_task(guarded(probes.WORKER, probes.worker_line()))
    lines = await guarded(probes.DATABASE, probes.database_line())
    lines += await guarded(probes.REDIS, probes.redis_line(settings))
    hotels: list[probes.Hotel] = []
    try:
        hotels, broken = await probes.load_hotels()
    except Exception as exc:
        broken = [fail("Отели", f"список не прочитан: {type(exc).__name__}")]
    lines += broken
    lines += await guarded(probes.FILES, probes.file_storage_line(storage))
    lines += await guarded(probes.ENCRYPTION, probes.encryption_line(settings, storage, hotels))
    lines += await guarded(probes.ANTIVIRUS, probes.antivirus_line(scanner))
    lines += await guarded(probes.PUSH, probes.push_line(settings))
    build = provider_for or gateway.build_provider
    lines += await guarded("Модель", probes.model_lines(settings, hotels, build))
    lines += await guarded(probes.KNOWLEDGE, probes.knowledge_lines(settings, hotels))
    lines += await guarded(probes.TELEGRAM, probes.telegram_line(settings, transport))
    for port in ports.GENERIC_PORTS:
        lines += await guarded(PORT_LINES[port].name, ports.port_line(port, settings))
    lines += await worker
    for hotel in hotels:
        lines += tenant_switched_off(hotel.slug, hotel.config, settings)
    contradictions = settings_contradictions(settings) + [
        line
        for hotel in hotels
        for line in tenant_contradictions(hotel.slug, hotel.config, settings)
    ]
    lines += contradictions or [
        ok("Противоречия настроек", "у включённого есть ключи, модели и адаптеры")
    ]
    return lines


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hospitality.tools.release_check",
        description="Проверка сервера после обновления: каждая включённая функция — делом.",
    )
    parser.add_argument(
        "--alerter",
        action="store_true",
        help="часть для контейнера alerter: цикл алертера, тракт алертов, бэкапы",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; возвращает код возврата процесса."""
    args = _build_parser().parse_args(argv)
    settings = get_settings()
    # Только предупреждения: журнал шлюза и адаптеров не должен тонуть таблицу.
    configure_logging("WARNING")
    if args.alerter:
        from hospitality.tools.release_check_alerter import run_alerter_checks

        lines = asyncio.run(run_alerter_checks(settings))
        title = _ALERTER_TITLE
    else:
        lines = asyncio.run(run_app_checks(settings))
        title = _APP_TITLE
    print(render(title, lines))
    return exit_code(lines)


if __name__ == "__main__":  # pragma: no cover — точка входа процесса
    sys.exit(main())
