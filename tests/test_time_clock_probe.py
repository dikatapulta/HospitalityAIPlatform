"""Проба терминала `hospitality.tools.time_clock_probe` против симулятора (spec 0096 §3, #1480).

Вывод уходит в публичный issue: в нём нет номеров работников и пароля связи. Итог — какой
адаптер подходит (ADR-028 §3): журнал читается, режим контроля доступа, пустой терминал.
"""

from __future__ import annotations

import socket
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hospitality.integrations.time_clock.zk_pull import ZkClient, ZkError
from hospitality.tools import time_clock_probe
from tests.zk_terminal_sim import TerminalSim

ZONE = ZoneInfo("Asia/Almaty")
CLOCK = datetime(2026, 12, 21, 14, 0, 42, tzinfo=ZONE)
NOW = datetime(2026, 12, 21, 9, 0, 0, tzinfo=UTC)  # 14:00:00 в Алматы
NUMBERS = ("W-000111", "W-000222")  # выдуманные, не похожие на ИИН


async def _probe(terminal: TerminalSim, password: int = 0) -> tuple[list[str], ZkError | None]:
    lines: list[str] = []
    client = ZkClient("127.0.0.1", port=terminal.port, zone=ZONE, password=password, timeout=2)
    try:
        await time_clock_probe.probe(client, lines.append, lambda: NOW)
    except ZkError as error:
        return lines, error
    finally:
        await terminal.stop()
    return lines, None


async def test_readable_journal_report_has_no_worker_numbers() -> None:
    start = datetime(2026, 12, 1, 8, 0, tzinfo=ZONE)
    records = [
        (NUMBERS[i % 2], start + timedelta(hours=9 * (i % 2), days=i // 2), i % 2) for i in range(4)
    ]
    terminal = await TerminalSim(clock=CLOCK, records=records, record_size=49, users=2).start()

    lines, error = await _probe(terminal)

    assert error is None
    assert lines == [
        "Проба терминала — только чтение, терминал не меняется.",
        "Модель: SpeedFace-V5L",
        "Платформа: ZAM180_TFT",
        "Прошивка: Ver 6.60 Apr 28 2021",
        "Часы терминала: спешат на 42 с",
        "Людей в терминале: 2 (сам список не читается)",
        "Записей в журнале отметок: 4, запись — 49 байт",
        "Журнал: с 01.12.2026 08:00 по 02.12.2026 17:00 (время терминала)",
        "Состояния в записях: 0 приход: 2 · 1 уход: 2",
        "Итог: журнал отметок читается — подходит чтение по 4370 "
        "(адаптер zk_pull, второй PR #1480).",
    ]
    assert not any(number in line for line in lines for number in NUMBERS)


async def test_access_control_mode_verdict() -> None:
    terminal = await TerminalSim(clock=CLOCK - timedelta(seconds=90), users=48).start()

    lines, error = await _probe(terminal)

    assert error is None
    assert "Часы терминала: отстают на 48 с" in lines
    assert lines[-1].startswith(
        "Итог: людей в терминале 48, а журнал отметок пуст — похоже на режим «контроль доступа»"
    )


async def test_empty_terminal_and_counter_without_journal() -> None:
    empty = await TerminalSim(clock=CLOCK - timedelta(seconds=42), users=0).start()
    lines, _ = await _probe(empty)
    assert "Часы терминала: совпадают с часами этого компьютера" in lines
    assert lines[-1] == "Итог: в терминале нет ни людей, ни отметок — тот ли это терминал?"

    lost = await TerminalSim(clock=CLOCK, counted_records=[5, 5]).start()
    lines, _ = await _probe(lost)
    assert lines[-1].startswith("Итог: счётчик терминала — 5 записей, а журнал пришёл пустым.")


async def test_rejected_password_and_unknown_format_lines() -> None:
    locked = await TerminalSim(clock=CLOCK, password=4242).start()
    lines, error = await _probe(locked, password=1)
    assert lines == [] and error is not None
    assert time_clock_probe._failure_line(error) == (
        "Проба не удалась (ERR-CLOCK-002): терминал отклонил пароль связи — уточните его у IT "
        "отеля или подрядчика."
    )

    odd = await TerminalSim(clock=CLOCK, raw_journal=bytes(44 * 3), record_size=44).start()
    lines, error = await _probe(odd)
    assert lines[1] == "Модель: SpeedFace-V5L"  # что успели — напечатано до сбоя
    assert error is not None
    assert time_clock_probe._failure_line(error).startswith(
        "Проба не удалась (ERR-CLOCK-003): журнал прочитан, но не разобран — записей 3, "
        "длина 132 байт, запись — 44 байт;"
    )


def test_main_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        port = str(spare.getsockname()[1])
    monkeypatch.setenv(time_clock_probe.COMM_KEY_ENV, "777123")
    assert time_clock_probe.main(["--host", "127.0.0.1", "--port", port, "--timeout", "1"]) == 1
    out = capsys.readouterr().out
    assert "Проба не удалась (ERR-CLOCK-001): терминал не отвечает" in out
    assert "777123" not in out

    monkeypatch.setenv(time_clock_probe.COMM_KEY_ENV, "12ab")
    assert time_clock_probe.main(["--host", "127.0.0.1"]) == 2
    monkeypatch.delenv(time_clock_probe.COMM_KEY_ENV)
    assert time_clock_probe.main(["--host", "127.0.0.1", "--zone", "Mars/Base"]) == 2
    assert "Неверный ввод" in capsys.readouterr().err


def test_password_without_terminal_input_is_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert time_clock_probe._password(None) == 0
    assert time_clock_probe._password(" 5 ") == 5
