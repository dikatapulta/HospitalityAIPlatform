"""Проба терминала учёта времени по TCP 4370 — только чтение (spec 0096 §3, ADR-028 §3, #1480).

Запуск — с ноутбука в сети отеля, шаги — рунбук табеля, раздел «Проба терминала»:

    .venv/bin/python -m hospitality.tools.time_clock_probe --host <адрес терминала>

Пароль связи — переменная `TIME_CLOCK_COMM_KEY` или вопрос в терминале (Enter — пароля нет);
аргументом он не передаётся: аргументы видны в списке процессов и в истории оболочки.

Печатает модель, прошивку, людей и записей в терминале, размер записи, период журнала,
состояния «вход/выход» и расхождение часов, а последней строкой — итог: какой адаптер
подходит (таблица ADR-028 §3). Номеров работников, адреса и пароля в выводе нет — вывод
можно целиком вставить в issue. Терминал не меняется: клиент умеет только читать.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hospitality.integrations.time_clock.zk_pull import (
    DEFAULT_PORT,
    Journal,
    ZkClient,
    ZkError,
    ZkRecordFormatError,
)
from hospitality.shared.ports.time_clock import TerminalFailure

COMM_KEY_ENV: Final = "TIME_CLOCK_COMM_KEY"
DEFAULT_ZONE: Final = "Asia/Almaty"
_STATE_NAMES: Final = {
    0: "приход",
    1: "уход",
    2: "уход на перерыв",
    3: "с перерыва",
    4: "сверхурочно приход",
    5: "сверхурочно уход",
}
_FAILURE_HINTS: Final = {
    TerminalFailure.UNREACHABLE: (
        "терминал не отвечает по этому адресу и порту — проверьте адрес, что ноутбук в сети "
        "отеля и что порт открыт"
    ),
    TerminalFailure.AUTH_REJECTED: (
        "терминал отклонил пароль связи — уточните его у IT отеля или подрядчика"
    ),
    TerminalFailure.LOG_UNREADABLE: "терминал ответил не по протоколу",
}


def _drift_line(terminal: datetime, now: datetime) -> str:
    drift = round((terminal - now).total_seconds())
    if abs(drift) <= 1:
        return "Часы терминала: совпадают с часами этого компьютера"
    verb = "спешат" if drift > 0 else "отстают"
    return f"Часы терминала: {verb} на {abs(drift)} с"


def _journal_lines(journal: Journal, users: int) -> list[str]:
    size = f", запись — {journal.record_size} байт" if journal.record_size else ""
    lines = [f"Записей в журнале отметок: {journal.counted}{size}"]
    if journal.records:
        first = min(record.local_time for record in journal.records)
        last = max(record.local_time for record in journal.records)
        lines.append(f"Журнал: с {first:%d.%m.%Y %H:%M} по {last:%d.%m.%Y %H:%M} (время терминала)")
        states = Counter(record.state for record in journal.records)
        lines.append(
            "Состояния в записях: "
            + " · ".join(
                f"{state} {_STATE_NAMES.get(state, '—')}: {count}"
                for state, count in sorted(states.items())
            )
        )
        lines.append(
            "Итог: журнал отметок читается — подходит чтение по 4370 "
            "(адаптер zk_pull, второй PR #1480)."
        )
    elif journal.counted:
        lines.append(
            f"Итог: счётчик терминала — {journal.counted} записей, а журнал пришёл пустым. "
            "Пришлите этот вывод окну."
        )
    elif users:
        lines.append(
            f"Итог: людей в терминале {users}, а журнал отметок пуст — похоже на режим "
            "«контроль доступа»: по 4370 читать нечего, источник — файл программы подрядчика "
            "(punch_file)."
        )
    else:
        lines.append("Итог: в терминале нет ни людей, ни отметок — тот ли это терминал?")
    return lines


def _failure_line(error: ZkError) -> str:
    if isinstance(error, ZkRecordFormatError):
        size = f", запись — {error.record_size} байт" if error.record_size else ""
        return (
            f"Проба не удалась ({error.code}): журнал прочитан, но не разобран — записей "
            f"{error.records}, длина {error.total_bytes} байт{size}; {error.detail}. "
            "Пришлите этот вывод окну: формат дописывается в клиент."
        )
    return f"Проба не удалась ({error.code}): {_FAILURE_HINTS[error.failure]}."


async def probe(client: ZkClient, echo: Callable[[str], None], now: Callable[[], datetime]) -> None:
    """Чтение терминала по шагам; печатает каждую строку сразу — при сбое видно, что успели."""
    async with client:
        echo("Проба терминала — только чтение, терминал не меняется.")
        info = await client.device_info()
        echo(f"Модель: {info.model or 'терминал не сообщает'}")
        echo(f"Платформа: {info.platform or 'терминал не сообщает'}")
        echo(f"Прошивка: {info.firmware or 'терминал не сообщает'}")
        echo(_drift_line(await client.read_time(), now()))
        counters = await client.read_counters()
        echo(f"Людей в терминале: {counters.users} (сам список не читается)")
        for line in _journal_lines(await client.read_journal(), counters.users):
            echo(line)


def _password(raw: str | None) -> int:
    if raw is None:
        raw = (
            getpass.getpass("Пароль связи терминала (Enter — без пароля): ")
            if (sys.stdin.isatty())
            else ""
        )
    raw = raw.strip() or "0"
    if not raw.isdigit() or int(raw) > 0xFFFFFFFF:
        raise ValueError("пароль связи — только цифры")
    return int(raw)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hospitality.tools.time_clock_probe",
        description="Проба терминала учёта времени по TCP 4370 — только чтение (spec 0096 §3).",
    )
    parser.add_argument("--host", required=True, help="Адрес терминала в сети отеля.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Порт (по умолчанию 4370).")
    parser.add_argument(
        "--zone", default=DEFAULT_ZONE, help=f"Пояс отеля (по умолчанию {DEFAULT_ZONE})."
    )
    parser.add_argument(
        "--timeout", type=float, default=10.0, help="Сколько ждать ответа, секунд (10)."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI: 0 — терминал прочитан, 1 — терминал не отдал данные, 2 — неверный ввод."""
    args = _build_parser().parse_args(argv)
    try:
        zone = ZoneInfo(args.zone)
        password = _password(os.environ.get(COMM_KEY_ENV))
    except (ValueError, ZoneInfoNotFoundError) as error:
        print(f"Неверный ввод: {error}", file=sys.stderr)
        return 2
    client = ZkClient(args.host, port=args.port, password=password, zone=zone, timeout=args.timeout)
    try:
        asyncio.run(probe(client, print, lambda: datetime.now(UTC)))
    except ZkError as error:
        print(_failure_line(error))
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover — точка входа; логика покрыта тестами
    raise SystemExit(main())
