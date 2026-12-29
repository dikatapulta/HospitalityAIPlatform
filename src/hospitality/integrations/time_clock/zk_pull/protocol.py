"""Протокол терминала ZKTeco по TCP 4370 — чистые функции, без сети (ADR-028 §4, #1480).

Написано по открытому описанию протокола (`github.com/adrobinoga/zk-protocol`: кадр, заголовок,
контрольная сумма, время, счётчики, чтение журнала буфером, запись 40 байт); хэш пароля связи
сверен с `make_commkey` библиотеки openzk (MIT), запись 49 байт SpeedFace-V5L — с раскладкой
pyzk PR #222, записи 8 и 16 байт — с описаниями сторонних клиентов. Код GPL-библиотеки pyzk
не переносился. На живом терминале отеля раскладки сверяет проба
(`hospitality.tools.time_clock_probe`).

Белый список — `READ_ONLY_COMMANDS`: клиент не умеет отправить ничего, кроме этих команд.
Команд, меняющих терминал (отключение, очистка журнала, установка времени, замок, запись
настроек), и чтения списка людей здесь нет вовсе.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Final

from hospitality.shared.ports.time_clock import TerminalFailure

# Кадр TCP: метка 50 50 82 7D и длина пакета (заголовок 8 байт + данные), little endian.
FRAME_MAGIC: Final = b"\x50\x50\x82\x7d"
FRAME_PREFIX: Final = struct.Struct("<4sI")
HEADER: Final = struct.Struct("<4H")  # команда, контрольная сумма, сессия, номер ответа
MAX_PACKET_BYTES: Final = 1 << 20  # больше одного куска буфера терминал не шлёт

# Команды клиента.
CMD_CONNECT: Final = 1000
CMD_EXIT: Final = 1001
CMD_AUTH: Final = 1102
CMD_GET_VERSION: Final = 1100
CMD_OPTIONS_RRQ: Final = 11
CMD_GET_FREE_SIZES: Final = 50
CMD_GET_TIME: Final = 201
CMD_PREPARE_BUFFER: Final = 1503  # CMD_DATA_WRRQ описания
CMD_READ_BUFFER: Final = 1504  # CMD_DATA_RDY описания
CMD_FREE_DATA: Final = 1502
CMD_ATTLOG_RRQ: Final = 13  # что положить в буфер: журнал отметок

READ_ONLY_COMMANDS: Final = frozenset(
    {
        CMD_CONNECT,
        CMD_AUTH,
        CMD_EXIT,
        CMD_GET_VERSION,
        CMD_OPTIONS_RRQ,
        CMD_GET_FREE_SIZES,
        CMD_GET_TIME,
        CMD_PREPARE_BUFFER,
        CMD_READ_BUFFER,
        CMD_FREE_DATA,
    }
)
# Сведения об устройстве, которые клиент спрашивает по имени: модель и платформа.
# Серийный номер не спрашивается — вывод пробы уходит в публичный issue.
READ_OPTIONS: Final = ("~DeviceName", "~Platform")

# Ответы терминала.
CMD_PREPARE_DATA: Final = 1500
CMD_DATA: Final = 1501
CMD_ACK_OK: Final = 2000
CMD_ACK_ERROR: Final = 2001
CMD_ACK_UNAUTH: Final = 2005

# Запрос буфера журнала: 01, команда, два нуля — 11 байт, как в описании протокола.
PREPARE_BUFFER: Final = struct.Struct("<bhii")
READ_BUFFER: Final = struct.Struct("<ii")  # смещение и длина куска
MAX_CHUNK: Final = 0xFFC0
# Потолок буфера журнала: 200 000 записей по 49 байт — около 10 МБ; больше — не журнал.
MAX_JOURNAL_BYTES: Final = 64 << 20
REPLY_ID_MODULO: Final = 0xFFFF

# Счётчики CMD_GET_FREE_SIZES — 4-байтовые целые по смещениям описания.
_USERS_OFFSET: Final = 16
_RECORDS_OFFSET: Final = 32
_SIZES_MIN_BYTES: Final = 36

_ERROR_CODES: Final = {
    TerminalFailure.UNREACHABLE: "ERR-CLOCK-001",
    TerminalFailure.AUTH_REJECTED: "ERR-CLOCK-002",
    TerminalFailure.LOG_UNREADABLE: "ERR-CLOCK-003",
}


class ZkError(Exception):
    """Терминал не отдал то, что спросили. `failure` — класс причины порта, `code` — ERR-CLOCK-*.

    Текст — что не вышло, без адреса, пароля и номеров работников.
    """

    def __init__(self, failure: TerminalFailure, detail: str) -> None:
        super().__init__(f"{_ERROR_CODES[failure]} {failure.value}: {detail}")
        self.failure = failure
        self.detail = detail

    @property
    def code(self) -> str:
        return _ERROR_CODES[self.failure]


class ZkRecordFormatError(ZkError):
    """Журнал прочитан, но записи не разобраны: незнакомый размер или битая запись (ERR-CLOCK-003).

    `record_size` — сколько байт приходится на запись, если журнал делится на счётчик ровно.
    """

    def __init__(self, detail: str, *, total_bytes: int, records: int) -> None:
        super().__init__(TerminalFailure.LOG_UNREADABLE, detail)
        self.total_bytes = total_bytes
        self.records = records
        self.record_size = (
            total_bytes // records if records and total_bytes % records == 0 else None
        )


class ForbiddenCommandError(RuntimeError):
    """Программная ошибка: попытка отправить команду вне белого списка. До сети не доходит."""


@dataclass(frozen=True)
class Packet:
    command: int
    session_id: int
    reply_id: int
    data: bytes


@dataclass(frozen=True)
class Counters:
    """Счётчики терминала: сколько людей заведено и сколько записей в журнале отметок."""

    users: int
    records: int


@dataclass(frozen=True)
class ZkRecord:
    """Запись журнала отметок. Способ проверки (лицо, палец, карта) не берётся.

    `clock_user_id` — номер работника в терминале; `local_time` — время терминала в поясе,
    который клиенту дали (у терминала пояса нет); `state` — состояние «вход/выход» из записи:
    0 приход, 1 уход, 2 уход на перерыв, 3 возврат, 4 и 5 — сверхурочные приход и уход.
    """

    clock_user_id: str
    local_time: datetime
    state: int


def checksum(payload: bytes) -> int:
    """Контрольная сумма пакета: сумма 16-битных слов LE с переносом по кругу, затем инверсия.

    `payload` — заголовок с нулём на месте суммы и данные; нечётный хвост — младшим байтом.
    """
    if len(payload) % 2:
        payload += b"\x00"
    total: int = sum(word for (word,) in struct.iter_unpack("<H", payload))
    while total > 0xFFFF:
        total = (total & 0xFFFF) + (total >> 16)
    return total ^ 0xFFFF


def encode_packet(command: int, session_id: int, reply_id: int, data: bytes = b"") -> bytes:
    """Пакет в кадре TCP: метка, длина, заголовок с контрольной суммой, данные."""
    blank = HEADER.pack(command, 0, session_id, reply_id) + data
    header = HEADER.pack(command, checksum(blank), session_id, reply_id)
    return FRAME_PREFIX.pack(FRAME_MAGIC, HEADER.size + len(data)) + header + data


def read_frame_length(prefix: bytes) -> int:
    """Длина пакета из 8 байт кадра; чужая метка или нелепая длина — `ZkError` (не терминал ZK)."""
    magic, length = FRAME_PREFIX.unpack(prefix)
    if magic != FRAME_MAGIC or not HEADER.size <= length <= MAX_PACKET_BYTES:
        raise ZkError(TerminalFailure.UNREACHABLE, "reply is not a ZK frame")
    return int(length)


def decode_packet(body: bytes) -> Packet:
    """Пакет без 8 байт кадра. Контрольная сумма ответа не проверяется: целость держит TCP."""
    command, _checksum, session_id, reply_id = HEADER.unpack_from(body)
    return Packet(command, session_id, reply_id, body[HEADER.size :])


def comm_key(password: int, session_id: int, ticks: int = 50) -> bytes:
    """Хэш пароля связи для CMD_AUTH (MakeKey SDK): разворот битов, сессия, «ZKSO», такты."""
    if not 0 <= password <= 0xFFFFFFFF:
        raise ValueError("comm key must fit in 32 bits")
    reversed_bits = int(f"{password:032b}"[::-1], 2)
    value = (reversed_bits + session_id) & 0xFFFFFFFF
    mixed = bytes(b ^ m for b, m in zip(value.to_bytes(4, "little"), b"ZKSO", strict=True))
    swapped = mixed[2:] + mixed[:2]
    tick = ticks & 0xFF
    return bytes((swapped[0] ^ tick, swapped[1] ^ tick, tick, swapped[3] ^ tick))


def encode_time(moment: datetime) -> int:
    """Время терминала в 4 байта: поля даты упакованы по 31 дню в месяце (описание протокола)."""
    days = ((moment.year % 100) * 12 + moment.month - 1) * 31 + moment.day - 1
    return days * 86400 + (moment.hour * 60 + moment.minute) * 60 + moment.second


def decode_time(raw: int, zone: tzinfo) -> datetime:
    """Обратное к `encode_time`; несуществующая дата (31 февраля) — `ValueError`."""
    raw, second = divmod(raw, 60)
    raw, minute = divmod(raw, 60)
    raw, hour = divmod(raw, 24)
    raw, day = divmod(raw, 31)
    year, month = divmod(raw, 12)
    return datetime(2000 + year, month + 1, day + 1, hour, minute, second, tzinfo=zone)


def parse_option(name: str, data: bytes) -> str | None:
    """Ответ CMD_OPTIONS_RRQ «имя=значение\\0» → значение; пусто или чужое имя — `None`."""
    text = data.split(b"\x00", 1)[0].decode("ascii", errors="replace")
    key, sep, value = text.partition("=")
    if not sep or key != name:
        return None
    return value.strip() or None


def parse_version(data: bytes) -> str | None:
    text = data.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    return text or None


def parse_counters(data: bytes) -> Counters:
    if len(data) < _SIZES_MIN_BYTES:
        raise ZkError(TerminalFailure.LOG_UNREADABLE, f"free sizes reply is {len(data)} bytes")
    (users,) = struct.unpack_from("<i", data, _USERS_OFFSET)
    (records,) = struct.unpack_from("<i", data, _RECORDS_OFFSET)
    if users < 0 or records < 0:
        raise ZkError(TerminalFailure.LOG_UNREADABLE, "negative counter")
    return Counters(users=users, records=records)


def prepare_attlog_request() -> bytes:
    """Данные CMD_PREPARE_BUFFER: положить в буфер журнал отметок — и ничего другого."""
    return PREPARE_BUFFER.pack(1, CMD_ATTLOG_RRQ, 0, 0)
