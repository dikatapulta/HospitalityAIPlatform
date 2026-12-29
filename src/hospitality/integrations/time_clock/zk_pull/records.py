"""Записи журнала отметок терминала ZKTeco: 8, 16, 40 и 49 байт (spec 0096 §10, #1480).

Буфер журнала — 4 байта общей длины записей и сами записи подряд. Размер одной записи терминал
не называет: он равен длине, делённой на счётчик записей (`CMD_GET_FREE_SIZES`). Незнакомый
размер — отказ ERR-CLOCK-003, без угадывания: формат новой прошивки дописывается сюда по пробе.

Раскладки (в скобках — байты; «способ» — способ проверки: лицо, палец, карта):
- 8 — внутренний номер терминала (2), способ (1), время (4), состояние (1); номер работника —
  внутренний номер: список людей, где он сопоставлен с номером на экране, не читается;
- 16 — номер числом (4), время (4), способ (1), состояние (1), резерв (2), код работы (4);
- 40 — внутренний номер (2), номер строкой до NUL (24), способ (1), время (4), состояние (1),
  резерв (8);
- 49 — как 40, но резерв 12 и 5 байт добивки (SpeedFace-V5L).

Способ проверки и код работы не берутся (ADR-028: только номер, время, направление).
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from datetime import tzinfo
from typing import Final

from hospitality.integrations.time_clock.zk_pull.protocol import (
    ZkRecord,
    ZkRecordFormatError,
    decode_time,
)

_TOTAL: Final = struct.Struct("<I")
_R8: Final = struct.Struct("<HBIB")
_R16: Final = struct.Struct("<IIBB2sI")
_R40: Final = struct.Struct("<H24sBIB8s")
_R49: Final = struct.Struct("<H24sBIB12s5x")


def _from_8(raw: bytes) -> tuple[str, int, int]:
    uid, _verify, moment, state = _R8.unpack(raw)
    return str(uid), moment, state


def _from_16(raw: bytes) -> tuple[str, int, int]:
    number, moment, _verify, state, _reserved, _workcode = _R16.unpack(raw)
    return str(number), moment, state


def _text_id(field: bytes) -> str:
    return field.split(b"\x00", 1)[0].decode("ascii")


def _from_40(raw: bytes) -> tuple[str, int, int]:
    _uid, number, _verify, moment, state, _reserved = _R40.unpack(raw)
    return _text_id(number), moment, state


def _from_49(raw: bytes) -> tuple[str, int, int]:
    _uid, number, _verify, moment, state, _reserved = _R49.unpack(raw)
    return _text_id(number), moment, state


LAYOUTS: Final[dict[int, Callable[[bytes], tuple[str, int, int]]]] = {
    _R8.size: _from_8,
    _R16.size: _from_16,
    _R40.size: _from_40,
    _R49.size: _from_49,
}


def journal_total(blob: bytes) -> int:
    """Общая длина записей из первых 4 байт буфера; пустой буфер — 0."""
    if not blob:
        return 0
    if len(blob) < _TOTAL.size:
        raise ZkRecordFormatError(
            "journal buffer shorter than its length field", total_bytes=0, records=0
        )
    total: int = _TOTAL.unpack_from(blob)[0]
    return total


def record_size(blob: bytes, records: int) -> int:
    """Размер записи по длине буфера и счётчику; не делится или незнакомый — ERR-CLOCK-003."""
    total = journal_total(blob)
    if len(blob) - _TOTAL.size < total:
        raise ZkRecordFormatError("journal buffer is truncated", total_bytes=total, records=records)
    if not records or total % records:
        raise ZkRecordFormatError(
            "journal length does not divide by the record counter",
            total_bytes=total,
            records=records,
        )
    size = total // records
    if size not in LAYOUTS:
        raise ZkRecordFormatError(f"unknown record size {size}", total_bytes=total, records=records)
    return size


def parse_records(blob: bytes, records: int, zone: tzinfo) -> tuple[ZkRecord, ...]:
    """Записи журнала. Пустой журнал — пусто; битая запись — ERR-CLOCK-003 с её порядковым номером.

    Номер записи в тексте отказа — порядковый в журнале (с 1), не номер работника.
    """
    if journal_total(blob) == 0:
        return ()
    size = record_size(blob, records)
    total = journal_total(blob)
    parse = LAYOUTS[size]
    body = blob[_TOTAL.size : _TOTAL.size + total]
    result = []
    for index, offset in enumerate(range(0, total, size), start=1):
        try:
            number, moment, state = parse(body[offset : offset + size])
            local_time = decode_time(moment, zone)
        except ValueError as exc:  # в том числе UnicodeDecodeError номера
            raise ZkRecordFormatError(
                f"record {index}: {type(exc).__name__}", total_bytes=total, records=records
            ) from None
        if not number or not number.isprintable() or number != number.strip():
            raise ZkRecordFormatError(
                f"record {index}: empty or unprintable user number",
                total_bytes=total,
                records=records,
            )
        result.append(ZkRecord(clock_user_id=number, local_time=local_time, state=state))
    return tuple(result)
