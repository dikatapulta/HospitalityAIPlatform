"""Клиент терминала ZKTeco против симулятора (spec 0096 §10, ADR-028 §4, #1480).

Пароль связи, записи 8, 16, 40 и 49 байт, журнал одним ответом и кусками, обрыв, молчание,
чужой ответ, пустой журнал режима контроля доступа, отметка между счётчиком и журналом.
Белый список: всё, что принял симулятор, — команды чтения; иное клиент не отправляет вовсе.
"""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hospitality.integrations.time_clock.zk_pull import (
    DeviceInfo,
    ForbiddenCommandError,
    ZkClient,
    ZkError,
    ZkRecordFormatError,
)
from hospitality.integrations.time_clock.zk_pull import protocol as zk
from hospitality.shared.ports.time_clock import TerminalFailure
from tests.zk_terminal_sim import TerminalSim

ZONE = ZoneInfo("Asia/Almaty")
START = datetime(2026, 12, 1, 8, 0, tzinfo=ZONE)


def _rows(count: int) -> list[tuple[str, datetime, int]]:
    return [(str(1000 + i % 7), START + timedelta(minutes=i), i % 2) for i in range(count)]


@pytest.fixture
async def sim() -> AsyncIterator[TerminalSim]:
    terminal = await TerminalSim(clock=START, records=_rows(5)).start()
    yield terminal
    await terminal.stop()


def _client(sim: TerminalSim, **kwargs: object) -> ZkClient:
    return ZkClient("127.0.0.1", port=sim.port, zone=ZONE, timeout=2.0, **kwargs)  # type: ignore[arg-type]


async def test_reads_device_time_counters_and_journal(sim: TerminalSim) -> None:
    async with _client(sim) as clock:
        info = await clock.device_info()
        moment = await clock.read_time()
        counters = await clock.read_counters()
        journal = await clock.read_journal()

    assert info == DeviceInfo("SpeedFace-V5L", "ZAM180_TFT", "Ver 6.60 Apr 28 2021")
    assert moment == START
    assert (counters.users, counters.records) == (3, 5)
    assert (journal.record_size, journal.counted) == (40, 5)
    assert [(r.clock_user_id, r.local_time, r.state) for r in journal.records] == _rows(5)
    await sim.until_received(zk.CMD_EXIT)
    assert sim.bad_checksums == 0
    assert set(sim.commands()) <= zk.READ_ONLY_COMMANDS
    assert sim.commands()[0] == zk.CMD_CONNECT
    assert sim.commands()[-1] == zk.CMD_EXIT


@pytest.mark.parametrize("size", [8, 16, 40, 49])
@pytest.mark.parametrize("chunked", [False, True])
async def test_long_journal_is_read_in_chunks(size: int, chunked: bool) -> None:
    count = 3000  # длиннее одного куска 0xFFC0 при любом размере записи, кроме 8
    terminal = await TerminalSim(
        clock=START, records=_rows(count), record_size=size, chunked=chunked
    ).start()
    try:
        async with _client(terminal) as clock:
            journal = await clock.read_journal()
    finally:
        await terminal.stop()

    assert len(journal.records) == count
    assert journal.record_size == size
    assert journal.records[-1].local_time == START + timedelta(minutes=count - 1)
    reads = [data for command, data in terminal.received if command == zk.CMD_READ_BUFFER]
    total = count * size + 4
    assert sum(zk.READ_BUFFER.unpack(data)[1] for data in reads) == total
    assert all(zk.READ_BUFFER.unpack(data)[1] <= zk.MAX_CHUNK for data in reads)
    assert zk.CMD_FREE_DATA in terminal.commands()


async def test_comm_key_accepted_and_rejected() -> None:
    terminal = await TerminalSim(clock=START, password=123456).start()
    try:
        async with _client(terminal, password=123456) as clock:
            assert (await clock.read_counters()).records == 0

        for wrong in (0, 654321):
            with pytest.raises(ZkError) as caught:
                async with _client(terminal, password=wrong):
                    pass
            assert caught.value.failure is TerminalFailure.AUTH_REJECTED
            assert caught.value.code == "ERR-CLOCK-002"
            assert "123456" not in str(caught.value)
    finally:
        await terminal.stop()
    assert set(terminal.commands()) <= zk.READ_ONLY_COMMANDS


async def test_access_control_mode_gives_empty_journal() -> None:
    terminal = await TerminalSim(clock=START, users=48, records=[]).start()
    try:
        async with _client(terminal) as clock:
            journal = await clock.read_journal()
            counters = await clock.read_counters()
    finally:
        await terminal.stop()
    assert (journal.records, journal.counted, counters.users) == ((), 0, 48)


async def test_punch_between_counter_and_journal_rereads_counter() -> None:
    terminal = await TerminalSim(clock=START, records=_rows(3), counted_records=[2, 3]).start()
    try:
        async with _client(terminal) as clock:
            journal = await clock.read_journal()
    finally:
        await terminal.stop()
    assert (len(journal.records), journal.counted, journal.record_size) == (3, 3, 40)


async def test_unknown_record_size_is_err_clock_003() -> None:
    terminal = await TerminalSim(clock=START, raw_journal=bytes(44 * 2), record_size=44).start()
    try:
        with pytest.raises(ZkRecordFormatError) as caught:
            async with _client(terminal) as clock:
                await clock.read_journal()
    finally:
        await terminal.stop()
    assert (caught.value.code, caught.value.record_size, caught.value.records) == (
        "ERR-CLOCK-003",
        44,
        2,
    )


@pytest.mark.parametrize("chunked", [False, True])
async def test_connection_lost_mid_read_is_unreachable(chunked: bool) -> None:
    terminal = await TerminalSim(
        clock=START, records=_rows(3000), chunked=chunked, drop_on=zk.CMD_READ_BUFFER
    ).start()
    try:
        with pytest.raises(ZkError) as caught:
            async with _client(terminal) as clock:
                await clock.read_journal()
    finally:
        await terminal.stop()
    assert caught.value.failure is TerminalFailure.UNREACHABLE
    assert caught.value.code == "ERR-CLOCK-001"


async def test_silent_terminal_times_out() -> None:
    terminal = await TerminalSim(clock=START, hang_on=zk.CMD_GET_TIME).start()
    try:
        with pytest.raises(ZkError) as caught:
            async with ZkClient("127.0.0.1", port=terminal.port, zone=ZONE, timeout=0.2) as clock:
                await clock.read_time()
    finally:
        await terminal.stop()
    assert caught.value.failure is TerminalFailure.UNREACHABLE


async def test_foreign_reply_is_not_a_terminal() -> None:
    terminal = await TerminalSim(clock=START, garbage_on=zk.CMD_CONNECT).start()
    try:
        with pytest.raises(ZkError) as caught:
            async with _client(terminal):
                pass
    finally:
        await terminal.stop()
    assert caught.value.failure is TerminalFailure.UNREACHABLE


async def test_closed_port_is_unreachable() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    with pytest.raises(ZkError) as caught:
        async with ZkClient("127.0.0.1", port=free_port, zone=ZONE, timeout=1.0):
            pass
    assert caught.value.code == "ERR-CLOCK-001"


async def test_command_outside_whitelist_never_reaches_terminal(sim: TerminalSim) -> None:
    async with _client(sim) as clock:
        before = len(sim.received)
        for command in (15, 14, 1003, 202, 12, 31, 9):  # очистка, отключение, время, замок...
            with pytest.raises(ForbiddenCommandError):
                await clock._exchange(command)
        assert len(sim.received) == before
