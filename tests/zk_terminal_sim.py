"""Симулятор терминала ZKTeco по TCP 4370 для тестов клиента и пробы (spec 0096 §10, #1480).

Сервер asyncio на 127.0.0.1: принимает кадры, проверяет их контрольную сумму, отвечает как
терминал и пишет каждую принятую команду в `received` — по нему тесты держат белый список.
Умеет пароль связи, журнал из записей 8, 16, 40 и 49 байт, ответ журналом сразу или кусками
(`CMD_PREPARE_DATA`, пакеты `CMD_DATA`, `CMD_ACK_OK`), обрыв и молчание на заданной команде,
пустой журнал режима контроля доступа и отметку, пришедшую между счётчиком и чтением журнала.
"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime

from hospitality.integrations.time_clock.zk_pull import protocol as zk

SESSION_ID = 0x4D21
INLINE_LIMIT = 1024  # журнал короче — ответом CMD_DATA на запрос буфера


def record_bytes(size: int, number: str, moment: datetime, state: int) -> bytes:
    """Одна запись журнала в раскладке `size` байт; способ проверки — лицо (15)."""
    raw_time = zk.encode_time(moment)
    if size == 8:
        return struct.pack("<HBIB", int(number), 15, raw_time, state)
    if size == 16:
        return struct.pack("<IIBB2sI", int(number), raw_time, 15, state, b"", 0)
    tail = b"\x00\x00\x00\x00\xff\x00\x00\x00" if size == 40 else bytes(size - 32)
    return struct.pack("<H24sBIB", 7, number.encode("ascii"), 15, raw_time, state) + tail


@dataclass
class TerminalSim:
    """Состояние терминала; `start()` поднимает сервер, `port` — его порт."""

    device_name: str = "SpeedFace-V5L"
    platform: str = "ZAM180_TFT"
    firmware: str = "Ver 6.60 Apr 28 2021"
    password: int = 0
    users: int = 3
    clock: datetime | None = None
    record_size: int = 40
    records: list[tuple[str, datetime, int]] = field(default_factory=list)
    raw_journal: bytes | None = None  # готовые байты записей вместо `records`
    counted_records: list[int] = field(default_factory=list)  # что отдавать счётчиком по очереди
    chunked: bool = False  # кусок — PREPARE_DATA, пакеты DATA, ACK_OK; иначе одним DATA
    data_packet: int = 4096
    drop_on: int | None = None  # оборвать соединение, получив эту команду
    hang_on: int | None = None  # молчать на эту команду
    garbage_on: int | None = None  # ответить не кадром ZK
    received: list[tuple[int, bytes]] = field(default_factory=list)
    bad_checksums: int = 0
    port: int = 0
    _server: asyncio.Server | None = None
    _handlers: set[asyncio.Task[None]] = field(default_factory=set)

    async def start(self) -> TerminalSim:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        for task in self._handlers:
            task.cancel()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def commands(self) -> list[int]:
        return [command for command, _ in self.received]

    async def until_received(self, command: int, seconds: float = 2.0) -> None:
        """Подождать, пока сервер разберёт команду: клиент закрывает соединение, не ожидая."""
        for _ in range(int(seconds / 0.01)):
            if command in self.commands():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"command {command} not received")

    def journal(self) -> bytes:
        body = self.raw_journal
        if body is None:
            body = b"".join(record_bytes(self.record_size, *row) for row in self.records)
        return struct.pack("<I", len(body)) + body

    def _counter(self) -> int:
        if self.counted_records:
            return self.counted_records.pop(0)
        if self.raw_journal is not None:
            return len(self.raw_journal) // self.record_size
        return len(self.records)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        authed = self.password == 0
        reply_to = 0
        blob = b""
        try:
            while True:
                prefix = await reader.readexactly(8)
                (length,) = struct.unpack_from("<I", prefix, 4)
                body = await reader.readexactly(length)
                command, check, _session, reply_to = struct.unpack_from("<4H", body)
                data = body[8:]
                self.received.append((command, data))
                blank = struct.pack("<4H", command, 0, _session, reply_to) + data
                if zk.checksum(blank) != check:
                    self.bad_checksums += 1
                if command == self.drop_on:
                    break
                if command == self.hang_on:
                    await asyncio.sleep(3600)
                if command == self.garbage_on:
                    writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    await writer.drain()
                    continue
                for answer, payload in self._answer(command, data, authed, blob):
                    writer.write(zk.encode_packet(answer, SESSION_ID, reply_to, payload))
                await writer.drain()
                if command == zk.CMD_AUTH:
                    authed = data == zk.comm_key(self.password, SESSION_ID)
                if command == zk.CMD_PREPARE_BUFFER:
                    blob = self.journal()
                if command == zk.CMD_EXIT:
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def _answer(
        self, command: int, data: bytes, authed: bool, blob: bytes
    ) -> Iterator[tuple[int, bytes]]:
        if command == zk.CMD_CONNECT:
            yield (zk.CMD_ACK_OK if authed else zk.CMD_ACK_UNAUTH), b""
        elif command == zk.CMD_AUTH:
            ok = data == zk.comm_key(self.password, SESSION_ID)
            yield (zk.CMD_ACK_OK if ok else zk.CMD_ACK_UNAUTH), b""
        elif not authed:
            yield zk.CMD_ACK_UNAUTH, b""
        elif command == zk.CMD_OPTIONS_RRQ:
            name = data.rstrip(b"\x00").decode()
            value = {"~DeviceName": self.device_name, "~Platform": self.platform}.get(name)
            if value is None:
                yield zk.CMD_ACK_ERROR, b""
            else:
                yield zk.CMD_ACK_OK, f"{name}={value}\x00".encode()
        elif command == zk.CMD_GET_VERSION:
            yield zk.CMD_ACK_OK, self.firmware.encode() + b"\x00"
        elif command == zk.CMD_GET_TIME:
            assert self.clock is not None, "clock не задан"
            yield zk.CMD_ACK_OK, struct.pack("<I", zk.encode_time(self.clock))
        elif command == zk.CMD_GET_FREE_SIZES:
            sizes = [0] * 23
            sizes[4], sizes[8] = self.users, self._counter()
            yield zk.CMD_ACK_OK, struct.pack("<23i", *sizes)
        elif command == zk.CMD_PREPARE_BUFFER:
            yield from self._prepare(data)
        elif command == zk.CMD_READ_BUFFER:
            yield from self._chunk(data, blob)
        elif command in (zk.CMD_FREE_DATA, zk.CMD_EXIT):
            yield zk.CMD_ACK_OK, b""
        else:
            yield 0xFFFF, b""

    def _prepare(self, data: bytes) -> Iterator[tuple[int, bytes]]:
        if data != zk.prepare_attlog_request():
            yield zk.CMD_ACK_ERROR, b""
            return
        blob = self.journal()
        if len(blob) <= INLINE_LIMIT:
            yield zk.CMD_DATA, blob
        else:
            yield zk.CMD_ACK_OK, b"\x00" + struct.pack("<III", len(blob), len(blob), 0)

    def _chunk(self, data: bytes, blob: bytes) -> Iterator[tuple[int, bytes]]:
        start, size = struct.unpack("<ii", data)
        piece = blob[start : start + size]
        if not self.chunked:
            yield zk.CMD_DATA, piece
            return
        yield zk.CMD_PREPARE_DATA, struct.pack("<I", len(piece)) + b"\x00\x00\x01\x00"
        for offset in range(0, len(piece), self.data_packet):
            yield zk.CMD_DATA, piece[offset : offset + self.data_packet]
        yield zk.CMD_ACK_OK, b""
