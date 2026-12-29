"""Клиент терминала ZKTeco по TCP 4370 — только чтение (ADR-028 §4, spec 0096 §3, #1480).

Умеет ровно: соединение, пароль связи, сведения об устройстве, время, счётчики, журнал отметок,
выход. Каждый запрос идёт через `_exchange`, а тот не отправит команду вне
`protocol.READ_ONLY_COMMANDS`; буфер просится только под журнал отметок. Терминал на время
чтения не отключается: клиент читает снимок журнала, отметки идут своим чередом.

Сбой — `ZkError` с классом причины порта (`TerminalFailure`) и кодом ERR-CLOCK-*: нет связи или
ответ не кадр ZK — 001, пароль связи отклонён — 002, ответ не по протоколу или журнал не
разобран — 003. Логов и метрик здесь нет: их пишет вызывающий — проба печатает итог,
адаптер `zk_pull` (второй PR #1480) — лог и метрики вокруг порта.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct
from dataclasses import dataclass
from datetime import datetime, tzinfo
from types import TracebackType
from typing import Final, Self

from hospitality.integrations.time_clock.zk_pull.protocol import (
    CMD_ACK_OK,
    CMD_ACK_UNAUTH,
    CMD_AUTH,
    CMD_CONNECT,
    CMD_DATA,
    CMD_EXIT,
    CMD_FREE_DATA,
    CMD_GET_FREE_SIZES,
    CMD_GET_TIME,
    CMD_GET_VERSION,
    CMD_OPTIONS_RRQ,
    CMD_PREPARE_BUFFER,
    CMD_PREPARE_DATA,
    CMD_READ_BUFFER,
    FRAME_PREFIX,
    MAX_CHUNK,
    MAX_JOURNAL_BYTES,
    READ_BUFFER,
    READ_ONLY_COMMANDS,
    READ_OPTIONS,
    REPLY_ID_MODULO,
    Counters,
    ForbiddenCommandError,
    Packet,
    ZkError,
    ZkRecord,
    ZkRecordFormatError,
    comm_key,
    decode_packet,
    decode_time,
    encode_packet,
    parse_counters,
    parse_option,
    parse_version,
    prepare_attlog_request,
    read_frame_length,
)
from hospitality.integrations.time_clock.zk_pull.records import (
    journal_total,
    parse_records,
    record_size,
)
from hospitality.shared.ports.time_clock import TerminalFailure

DEFAULT_PORT: Final = 4370
DEFAULT_TIMEOUT_SECONDS: Final = 10.0
_U32: Final = struct.Struct("<I")


@dataclass(frozen=True)
class DeviceInfo:
    """Модель, платформа и прошивка; `None` — терминал не сообщает."""

    model: str | None
    platform: str | None
    firmware: str | None


@dataclass(frozen=True)
class Journal:
    """Журнал отметок одним снимком: записи, размер записи в байтах и счётчик терминала."""

    records: tuple[ZkRecord, ...]
    record_size: int | None
    counted: int


class ZkClient:
    """Соединение с одним терминалом. Использование — `async with ZkClient(...) as clock:`.

    `password` — пароль связи терминала (Comm Key, 0 — не задан); `zone` — пояс отеля: время
    терминала местное и без пояса, клиент отдаёт его в этом поясе.
    """

    def __init__(
        self,
        host: str,
        *,
        zone: tzinfo,
        port: int = DEFAULT_PORT,
        password: int = 0,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._host = host
        self._port = port
        self._password = password
        self._zone = zone
        self._timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._session_id = 0
        self._reply_id = 0

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def connect(self) -> None:
        """Соединение и, если терминал просит, пароль связи."""
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port), self._timeout
            )
        except (OSError, TimeoutError) as exc:
            raise ZkError(TerminalFailure.UNREACHABLE, f"connect: {type(exc).__name__}") from None
        try:
            await self._open_session()
        except BaseException:
            await self.close()
            raise

    async def _open_session(self) -> None:
        reply = await self._exchange(CMD_CONNECT)
        self._session_id = reply.session_id
        if reply.command == CMD_ACK_UNAUTH:
            auth = await self._exchange(CMD_AUTH, comm_key(self._password, self._session_id))
            if auth.command != CMD_ACK_OK:
                raise ZkError(TerminalFailure.AUTH_REJECTED, "comm key rejected")
        elif reply.command != CMD_ACK_OK:
            raise ZkError(TerminalFailure.UNREACHABLE, f"connect answered {reply.command}")

    async def close(self) -> None:
        """Выход и закрытие соединения; сбой на выходе не мешает закрыть."""
        writer, self._writer = self._writer, None
        if writer is None:
            return
        with contextlib.suppress(OSError, TimeoutError):
            writer.write(encode_packet(CMD_EXIT, self._session_id, self._reply_id))
            await asyncio.wait_for(writer.drain(), self._timeout)
        writer.close()
        with contextlib.suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), self._timeout)
        self._reader = None

    async def device_info(self) -> DeviceInfo:
        model, platform = [await self._read_option(name) for name in READ_OPTIONS]
        version = await self._exchange(CMD_GET_VERSION)
        firmware = parse_version(version.data) if version.command == CMD_ACK_OK else None
        return DeviceInfo(model=model, platform=platform, firmware=firmware)

    async def read_time(self) -> datetime:
        """Часы терминала в поясе `zone`."""
        reply = self._expect_ok(await self._exchange(CMD_GET_TIME), "get time")
        if len(reply.data) < _U32.size:
            raise ZkError(TerminalFailure.LOG_UNREADABLE, "time reply is too short")
        try:
            return decode_time(_U32.unpack_from(reply.data)[0], self._zone)
        except ValueError:
            raise ZkError(TerminalFailure.LOG_UNREADABLE, "terminal time is not a date") from None

    async def read_counters(self) -> Counters:
        reply = self._expect_ok(await self._exchange(CMD_GET_FREE_SIZES), "free sizes")
        return parse_counters(reply.data)

    async def read_journal(self) -> Journal:
        """Весь журнал отметок. Отметка, пришедшая между счётчиком и буфером, сбивает деление
        длины на счётчик — тогда счётчик читается ещё раз; не помогло — ERR-CLOCK-003."""
        counters = await self.read_counters()
        blob = await self._read_attlog_buffer()
        if journal_total(blob) == 0:
            return Journal(records=(), record_size=None, counted=counters.records)
        try:
            record_size(blob, counters.records)
        except ZkRecordFormatError:
            again = await self.read_counters()
            if again.records == counters.records:
                raise
            counters = again
        records = parse_records(blob, counters.records, self._zone)
        return Journal(
            records=records,
            record_size=record_size(blob, counters.records),
            counted=counters.records,
        )

    async def _read_option(self, name: str) -> str | None:
        reply = await self._exchange(CMD_OPTIONS_RRQ, name.encode("ascii") + b"\x00")
        return parse_option(name, reply.data) if reply.command == CMD_ACK_OK else None

    async def _read_attlog_buffer(self) -> bytes:
        reply = await self._exchange(CMD_PREPARE_BUFFER, prepare_attlog_request())
        if reply.command == CMD_DATA:
            return reply.data
        self._expect_ok(reply, "prepare buffer")
        if len(reply.data) < 1 + _U32.size:
            raise ZkError(TerminalFailure.LOG_UNREADABLE, "prepare buffer reply is too short")
        (size,) = _U32.unpack_from(reply.data, 1)
        if size > MAX_JOURNAL_BYTES:
            raise ZkError(TerminalFailure.LOG_UNREADABLE, f"journal buffer is {size} bytes")
        chunks = [
            await self._read_chunk(start, min(MAX_CHUNK, size - start))
            for start in range(0, size, MAX_CHUNK)
        ]
        await self._exchange(CMD_FREE_DATA)
        return b"".join(chunks)

    async def _read_chunk(self, start: int, length: int) -> bytes:
        reply = await self._exchange(CMD_READ_BUFFER, READ_BUFFER.pack(start, length))
        if reply.command == CMD_DATA:
            data = reply.data
        elif reply.command == CMD_PREPARE_DATA:
            # Длина — в ответе; данные идут пакетами CMD_DATA, кусок закрывает CMD_ACK_OK.
            parts: list[bytes] = []
            received = 0
            while received < length:
                packet = await self._read_packet()
                if packet.command != CMD_DATA:
                    raise ZkError(
                        TerminalFailure.LOG_UNREADABLE, f"chunk interrupted by {packet.command}"
                    )
                parts.append(packet.data)
                received += len(packet.data)
            self._expect_ok(await self._read_packet(), "chunk end")
            data = b"".join(parts)
        else:
            raise ZkError(TerminalFailure.LOG_UNREADABLE, f"read buffer answered {reply.command}")
        if len(data) != length:
            raise ZkError(TerminalFailure.LOG_UNREADABLE, "chunk length mismatch")
        return data

    @staticmethod
    def _expect_ok(reply: Packet, what: str) -> Packet:
        if reply.command != CMD_ACK_OK:
            raise ZkError(TerminalFailure.LOG_UNREADABLE, f"{what} answered {reply.command}")
        return reply

    async def _exchange(self, command: int, data: bytes = b"") -> Packet:
        """Запрос и ответ. Команда вне белого списка — `ForbiddenCommandError` до сети."""
        if command not in READ_ONLY_COMMANDS:
            raise ForbiddenCommandError(f"command {command} is not in the read-only whitelist")
        if self._writer is None:
            raise ZkError(TerminalFailure.UNREACHABLE, "not connected")
        packet = encode_packet(command, self._session_id, self._reply_id, data)
        self._reply_id = (self._reply_id + 1) % REPLY_ID_MODULO
        try:
            self._writer.write(packet)
            await asyncio.wait_for(self._writer.drain(), self._timeout)
        except (OSError, TimeoutError) as exc:
            raise ZkError(TerminalFailure.UNREACHABLE, f"send: {type(exc).__name__}") from None
        return await self._read_packet()

    async def _read_packet(self) -> Packet:
        if self._reader is None:
            raise ZkError(TerminalFailure.UNREACHABLE, "not connected")
        try:
            prefix = await asyncio.wait_for(
                self._reader.readexactly(FRAME_PREFIX.size), self._timeout
            )
            body = await asyncio.wait_for(
                self._reader.readexactly(read_frame_length(prefix)), self._timeout
            )
        except (asyncio.IncompleteReadError, OSError, TimeoutError) as exc:
            raise ZkError(TerminalFailure.UNREACHABLE, f"receive: {type(exc).__name__}") from None
        return decode_packet(body)
