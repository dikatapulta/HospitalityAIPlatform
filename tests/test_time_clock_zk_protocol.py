"""Протокол терминала ZKTeco: кадр, контрольная сумма, пароль связи, время, записи (#1480).

Векторы контрольной суммы и запрос буфера журнала — примеры открытого описания протокола
(`adrobinoga/zk-protocol`); хэш пароля связи — по `make_commkey` openzk (MIT). Белый список
команд: клиент не знает ни одной команды, меняющей терминал (ADR-028 §4, spec 0096 §10).
"""

from __future__ import annotations

import struct
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from hospitality.integrations.time_clock.zk_pull import protocol as zk
from hospitality.integrations.time_clock.zk_pull.records import parse_records
from hospitality.shared.ports.time_clock import TerminalFailure
from tests.zk_terminal_sim import record_bytes

ZONE = ZoneInfo("Asia/Almaty")
MOMENT = datetime(2026, 12, 21, 9, 3, 15, tzinfo=ZONE)

# Команды, меняющие терминал или читающие людей: отключение и включение, перезагрузка,
# выключение, очистка данных и журнала, установка времени, замок, запись настроек, люди
# и шаблоны, удаление людей.
DANGEROUS = {1002, 1003, 1004, 1005, 14, 15, 202, 31, 12, 8, 9, 10, 18, 19, 20}


def test_checksum_matches_protocol_description_vectors() -> None:
    payload = bytes.fromhex("0b00f38d03005a4b4661636556657273696f6e00")
    assert zk.checksum(payload) == 0x175A
    # Нечётная длина данных: последний байт — младшим.
    packet = zk.encode_packet(zk.CMD_ACK_OK, 0x8DF3, 10, b"\x09")
    assert packet == bytes.fromhex("5050827d09000000") + bytes.fromhex("d007296af38d0a0009")


def test_frame_round_trip_and_foreign_frame_refused() -> None:
    packet = zk.encode_packet(zk.CMD_GET_TIME, 7, 3, b"abc")
    length = zk.read_frame_length(packet[:8])
    assert zk.decode_packet(packet[8 : 8 + length]) == zk.Packet(zk.CMD_GET_TIME, 7, 3, b"abc")

    with pytest.raises(zk.ZkError) as caught:
        zk.read_frame_length(b"HTTP/1.1")
    assert caught.value.failure is TerminalFailure.UNREACHABLE
    assert caught.value.code == "ERR-CLOCK-001"


@pytest.mark.parametrize(
    ("password", "session", "expected"),
    [(0, 0, "617d3279"), (1, 0, "61fd3279"), (0, 0x100, "617d3278")],
)
def test_comm_key_hash(password: int, session: int, expected: str) -> None:
    # Третий байт — сами такты (50), не XOR: младший байт сессии в хэш не попадает.
    assert zk.comm_key(password, session).hex() == expected


def test_comm_key_wraps_session_and_refuses_wide_password() -> None:
    assert len(zk.comm_key(0xFFFFFFFF, 0xFFFF)) == 4
    with pytest.raises(ValueError):
        zk.comm_key(1 << 32, 0)


def test_time_encoding_packs_31_day_months() -> None:
    utc_like = ZoneInfo("UTC")
    assert zk.encode_time(datetime(2000, 1, 1, tzinfo=utc_like)) == 0
    assert zk.encode_time(datetime(2000, 2, 1, tzinfo=utc_like)) == 31 * 86400
    assert zk.encode_time(datetime(2001, 1, 1, tzinfo=utc_like)) == 372 * 86400
    assert zk.decode_time(zk.encode_time(MOMENT), ZONE) == MOMENT
    with pytest.raises(ValueError):
        zk.decode_time(30 * 86400 + 31 * 86400, ZONE)  # 31 февраля


def test_options_version_and_counters() -> None:
    assert zk.parse_option("~DeviceName", b"~DeviceName=SpeedFace-V5L\x00") == "SpeedFace-V5L"
    assert zk.parse_option("~DeviceName", b"~Platform=ZAM180\x00") is None
    assert zk.parse_option("~DeviceName", b"~DeviceName=\x00") is None
    assert zk.parse_version(b"Ver 6.60 Apr 28 2021\x00") == "Ver 6.60 Apr 28 2021"

    sizes = [0] * 23
    sizes[4], sizes[8] = 12, 3456
    assert zk.parse_counters(struct.pack("<23i", *sizes)) == zk.Counters(users=12, records=3456)
    with pytest.raises(zk.ZkError) as caught:
        zk.parse_counters(b"\x00" * 20)
    assert caught.value.code == "ERR-CLOCK-003"


def test_whitelist_is_exactly_the_read_commands() -> None:
    expected = {1000, 1001, 1102, 1100, 11, 50, 201, 1503, 1504, 1502}
    assert expected == zk.READ_ONLY_COMMANDS
    assert not zk.READ_ONLY_COMMANDS & DANGEROUS
    # Модуль не знает номеров опасных команд: отправить их клиенту нечем.
    commands = {
        value for name, value in vars(zk).items() if name.startswith("CMD_") and type(value) is int
    }
    assert not commands & DANGEROUS
    # Буфер просится только под журнал отметок — пример запроса из описания протокола.
    assert zk.prepare_attlog_request() == bytes.fromhex("010d000000000000000000")
    assert zk.READ_OPTIONS == ("~DeviceName", "~Platform")


@pytest.mark.parametrize("size", [8, 16, 40, 49])
def test_each_record_layout_is_parsed(size: int) -> None:
    rows = [("101", MOMENT, 0), ("4321", MOMENT.replace(hour=18), 1)]
    body = b"".join(record_bytes(size, *row) for row in rows)
    blob = struct.pack("<I", len(body)) + body

    records = parse_records(blob, 2, ZONE)

    assert [(r.clock_user_id, r.local_time, r.state) for r in records] == rows


def test_long_text_number_of_40_byte_record() -> None:
    number = "990101300123"  # двенадцать знаков, как ИИН
    body = record_bytes(40, number, MOMENT, 0)
    assert parse_records(struct.pack("<I", len(body)) + body, 1, ZONE)[0].clock_user_id == number


def test_empty_journal_is_empty() -> None:
    assert parse_records(b"", 0, ZONE) == ()
    assert parse_records(struct.pack("<I", 0), 5, ZONE) == ()


def test_unknown_record_size_is_refused_without_guessing() -> None:
    blob = struct.pack("<I", 88) + bytes(88)

    with pytest.raises(zk.ZkRecordFormatError) as caught:
        parse_records(blob, 2, ZONE)

    error = caught.value
    assert (error.code, error.record_size, error.records, error.total_bytes) == (
        "ERR-CLOCK-003",
        44,
        2,
        88,
    )


def test_length_not_divisible_by_counter_and_truncated_buffer() -> None:
    body = record_bytes(40, "7", MOMENT, 0) * 3
    with pytest.raises(zk.ZkRecordFormatError) as caught:
        parse_records(struct.pack("<I", len(body)) + body, 7, ZONE)
    assert caught.value.record_size is None

    with pytest.raises(zk.ZkRecordFormatError, match="truncated"):
        parse_records(struct.pack("<I", len(body) + 40) + body, 4, ZONE)


def test_broken_record_names_its_position_not_the_number() -> None:
    good = record_bytes(40, "555001", MOMENT, 0)
    bad_time = struct.pack("<H24sBIB8s", 1, b"555002", 15, 61 * 86400, 0, b"")  # 31 февраля
    blob = struct.pack("<I", 80) + good + bad_time

    with pytest.raises(zk.ZkRecordFormatError) as caught:
        parse_records(blob, 2, ZONE)

    assert "record 2" in str(caught.value)
    assert "555002" not in str(caught.value)

    no_number = struct.pack("<H24sBIB8s", 1, b"", 15, zk.encode_time(MOMENT), 0, b"")
    with pytest.raises(zk.ZkRecordFormatError, match="record 1"):
        parse_records(struct.pack("<I", 40) + no_number, 1, ZONE)
