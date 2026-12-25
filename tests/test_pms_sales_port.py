"""Контрактные тесты порта PMS: отчёты для «Продаж» (spec 0100 §2, R-7, ADR-007).

Канон — `tests/test_pms_port.py`: один набор на все адаптеры, у каждого своя «выгрузка» —
`_Harness.publish_*` кладёт файл тем путём, каким его кладёт отель (у Fake — `set_*`, у адаптера
Opera — файл отчёта через `accept_sales_report`; маршруты — `test_pms_opera_sales_routes.py`).
Свой файл, а не строки в общем наборе: у тех отчётов свои окна (#1551, #1566).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Protocol

import pytest

from hospitality.integrations.pms import FakePmsAdapter, OperaReportPmsAdapter, issue_upload_token
from hospitality.integrations.pms.opera_report.sales_models import SalesReport
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope
from hospitality.shared.ports.pms import PmsPort
from hospitality.shared.ports.pms_sales import (
    PmsBlock,
    PmsBlockRoomType,
    PmsBlockSnapshot,
    PmsProduction,
    PmsProductionRow,
    PmsRoomTypeNight,
    PmsTypeAvailability,
)

_HOTEL = uuid.UUID("11111111-2222-3333-4444-555555555555")
_OTHER_HOTEL = uuid.UUID("66666666-7777-8888-9999-000000000000")
_NIGHT = date(2027, 4, 10)


def _matrix(free: dict[str, Sequence[int]]) -> list[PmsRoomTypeNight]:
    """Наличие: категория → свободно по ночам подряд с `_NIGHT`."""
    return [
        PmsRoomTypeNight(night=_NIGHT + timedelta(days=offset), room_type=room_type, free_rooms=n)
        for room_type, counts in free.items()
        for offset, n in enumerate(counts)
    ]


def _block(code: str, *types: PmsBlockRoomType, cutoff: date | None = None) -> PmsBlock:
    return PmsBlock(
        block_code=code,
        arrival=_NIGHT,
        departure=_NIGHT + timedelta(days=3),
        status="DEF",
        cutoff=cutoff,
        room_types=types or (PmsBlockRoomType(room_type="STD", rooms=30, picked_up=22),),
    )


def _revenue(
    segment: str, source: str, company: str | None, nights: int, revenue: str, *, month: int = 4
) -> PmsProductionRow:
    return PmsProductionRow(
        month=date(2027, month, 1),
        segment=segment,
        source=source,
        company=company,
        room_nights=nights,
        revenue=Decimal(revenue),
    )


class _Harness(Protocol):
    port: PmsPort

    async def publish_availability_by_type(
        self, tenant_id: uuid.UUID, rows: Sequence[PmsRoomTypeNight]
    ) -> None: ...

    async def publish_blocks(self, tenant_id: uuid.UUID, blocks: Sequence[PmsBlock]) -> None: ...

    async def publish_production(
        self, tenant_id: uuid.UUID, rows: Sequence[PmsProductionRow]
    ) -> None: ...


class _FakeHarness:
    def __init__(self) -> None:
        self.adapter = FakePmsAdapter()
        self.port: PmsPort = self.adapter

    async def publish_availability_by_type(
        self, tenant_id: uuid.UUID, rows: Sequence[PmsRoomTypeNight]
    ) -> None:
        self.adapter.set_availability_by_type(tenant_id, rows)

    async def publish_blocks(self, tenant_id: uuid.UUID, blocks: Sequence[PmsBlock]) -> None:
        self.adapter.set_blocks(tenant_id, blocks)

    async def publish_production(
        self, tenant_id: uuid.UUID, rows: Sequence[PmsProductionRow]
    ) -> None:
        self.adapter.set_production(tenant_id, rows)


def _type_file(rows: Sequence[PmsRoomTypeNight]) -> bytes:
    """Файл наличия по категориям по контракту spec 0100 §2: `date`, `room_type`, `free_rooms`."""
    lines = ["date,room_type,free_rooms"]
    lines += [f"{row.night},{row.room_type},{row.free_rooms}" for row in rows]
    return ("\n".join(lines) + "\n").encode()


def _blocks_file(blocks: Sequence[PmsBlock]) -> bytes:
    """Файл блоков: строка на блок и категорию, все необязательные колонки на месте."""
    lines = [
        "block_code;arrival;departure;status;cutoff_date;room_type;rooms;picked_up;arrived;"
        "cancelled"
    ]
    for block in blocks:
        cutoff = "" if block.cutoff is None else block.cutoff.isoformat()
        for item in block.room_types:
            lines.append(
                f"{block.block_code};{block.arrival};{block.departure};{block.status};{cutoff};"
                f"{item.room_type};{item.rooms};{item.picked_up};{item.arrived or 0};"
                f"{item.cancelled or 0}"
            )
    return ("\n".join(lines) + "\n").encode()


def _production_file(rows: Sequence[PmsProductionRow]) -> bytes:
    lines = ["month;segment;source;company;room_nights;revenue"]
    lines += [
        f"{r.month};{r.segment};{r.source};{r.company or ''};{r.room_nights};{r.revenue}"
        for r in rows
    ]
    return ("\n".join(lines) + "\n").encode()


class _OperaHarness:
    """Отель (тенант в БД, выпущенный токен) шлёт файл; часы — на 5 минут вперёд на файл."""

    def __init__(self) -> None:
        self.adapter = OperaReportPmsAdapter(max_guests=20)
        self.port: PmsPort = self.adapter
        self._clock = datetime(2027, 1, 10, 9, 0, tzinfo=UTC)
        self._hotels: set[uuid.UUID] = set()

    async def publish_availability_by_type(
        self, tenant_id: uuid.UUID, rows: Sequence[PmsRoomTypeNight]
    ) -> None:
        await self._hotel(tenant_id)
        await self.adapter.accept_sales_report(
            tenant_id, SalesReport.AVAILABILITY_BY_TYPE, _type_file(rows), now=self._clock
        )

    async def publish_blocks(self, tenant_id: uuid.UUID, blocks: Sequence[PmsBlock]) -> None:
        await self._hotel(tenant_id)
        await self.adapter.accept_sales_report(
            tenant_id, SalesReport.BLOCKS, _blocks_file(blocks), now=self._clock
        )

    async def publish_production(
        self, tenant_id: uuid.UUID, rows: Sequence[PmsProductionRow]
    ) -> None:
        await self._hotel(tenant_id)
        await self.adapter.accept_sales_report(
            tenant_id, SalesReport.PRODUCTION, _production_file(rows), now=self._clock
        )

    async def _hotel(self, tenant_id: uuid.UUID) -> None:
        if tenant_id not in self._hotels:
            async with platform_session_scope() as session:
                session.add(Tenant(id=tenant_id, slug=f"hotel-{tenant_id.hex[:8]}", name="Hotel"))
            await issue_upload_token(tenant_id)
            self._hotels.add(tenant_id)
        self._clock += timedelta(minutes=5)


ADAPTERS: dict[str, Callable[[], _Harness]] = {"fake": _FakeHarness, "opera_report": _OperaHarness}
_NEEDS_DATABASE = frozenset({"opera_report"})


@pytest.fixture(params=sorted(ADAPTERS))
def harness(request: pytest.FixtureRequest) -> _Harness:
    if request.param in _NEEDS_DATABASE:
        request.getfixturevalue("canonical_database")
    return ADAPTERS[request.param]()


async def test_nothing_before_the_first_files(harness: _Harness) -> None:
    assert await harness.port.fetch_availability_by_type(_HOTEL) is None
    assert await harness.port.fetch_blocks(_HOTEL) is None
    assert await harness.port.fetch_production(_HOTEL) is None


async def test_availability_by_type_is_the_latest_file_sorted(harness: _Harness) -> None:
    await harness.publish_availability_by_type(_HOTEL, _matrix({"STD": [5, 4], "DBL": [2, 0]}))
    await harness.publish_availability_by_type(_HOTEL, _matrix({"STD": [7, 6], "DBL": [-1, 3]}))

    taken = await harness.port.fetch_availability_by_type(_HOTEL)

    assert taken is not None
    assert taken.taken_at.utcoffset() == timedelta(0)
    assert taken.room_types == ("DBL", "STD")
    assert [(row.night, row.room_type, row.free_rooms) for row in taken.rows] == [
        (_NIGHT, "DBL", -1),
        (_NIGHT, "STD", 7),
        (_NIGHT + timedelta(days=1), "DBL", 3),
        (_NIGHT + timedelta(days=1), "STD", 6),
    ]


async def test_blocks_keep_counts_and_get_a_new_source_each_file(harness: _Harness) -> None:
    group = _block(
        "ACME0410",
        PmsBlockRoomType(room_type="DBL", rooms=10, picked_up=4, arrived=0, cancelled=1),
        PmsBlockRoomType(room_type="STD", rooms=20, picked_up=18, arrived=0, cancelled=0),
        cutoff=_NIGHT - timedelta(days=14),
    )
    await harness.publish_blocks(_HOTEL, [group])
    first = await harness.port.fetch_blocks(_HOTEL)
    await harness.publish_blocks(_HOTEL, [group])
    second = await harness.port.fetch_blocks(_HOTEL)

    assert first is not None and second is not None
    assert first.blocks == (group,)
    assert second.blocks == (group,)
    assert second.source_id != first.source_id


async def test_a_file_without_blocks_is_an_empty_snapshot(harness: _Harness) -> None:
    await harness.publish_blocks(_HOTEL, [_block("ACME0410")])
    await harness.publish_blocks(_HOTEL, [])

    taken = await harness.port.fetch_blocks(_HOTEL)

    assert taken is not None
    assert taken.blocks == ()


async def test_files_of_hotels_and_kinds_are_independent(harness: _Harness) -> None:
    await harness.publish_blocks(_HOTEL, [_block("ACME0410")])

    assert await harness.port.fetch_blocks(_OTHER_HOTEL) is None
    assert await harness.port.fetch_production(_HOTEL) is None
    assert await harness.port.fetch_availability_by_type(_HOTEL) is None


async def test_production_is_the_latest_file_with_all_its_months(harness: _Harness) -> None:
    march = _revenue("GRP", "TA", "Agency One", 90, "1800000.50", month=3)
    await harness.publish_production(_HOTEL, [march])
    april = [
        _revenue("GRP", "TA", "Agency One", 60, "1200000"),
        _revenue("IND", "WEB", None, 200, "7000000.25"),
        _revenue("IND", "WEB", "Company Two", 0, "-15000"),
    ]
    await harness.publish_production(_HOTEL, april)

    taken = await harness.port.fetch_production(_HOTEL)

    assert taken is not None
    assert taken.taken_at.utcoffset() == timedelta(0)
    assert set(taken.rows) == set(april)
    assert taken.months == {date(2027, 4, 1)}  # март ушёл вместе с прежним файлом
    assert await harness.port.fetch_production(_OTHER_HOTEL) is None


def _at() -> datetime:
    return datetime(2027, 1, 10, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "rows",
    [
        # Дыра в ночах.
        [PmsRoomTypeNight(_NIGHT, "STD", 1), PmsRoomTypeNight(_NIGHT + timedelta(2), "STD", 1)],
        # У второй ночи нет категории — «нет строки» не значит «мест нет».
        [
            PmsRoomTypeNight(_NIGHT, "DBL", 1),
            PmsRoomTypeNight(_NIGHT, "STD", 1),
            PmsRoomTypeNight(_NIGHT + timedelta(1), "STD", 1),
        ],
        # Повтор и обратный порядок.
        [PmsRoomTypeNight(_NIGHT, "STD", 1), PmsRoomTypeNight(_NIGHT, "STD", 2)],
        [PmsRoomTypeNight(_NIGHT + timedelta(1), "STD", 1), PmsRoomTypeNight(_NIGHT, "STD", 1)],
    ],
)
def test_availability_by_type_refuses_holes_and_repeats(rows: list[PmsRoomTypeNight]) -> None:
    with pytest.raises(ValueError):
        PmsTypeAvailability(taken_at=_at(), rows=tuple(rows))


def test_snapshot_types_check_themselves() -> None:
    with pytest.raises(ValueError, match="UTC"):
        PmsTypeAvailability(
            taken_at=datetime(2027, 1, 10, tzinfo=timezone(timedelta(hours=5))), rows=()
        )
    with pytest.raises(ValueError, match="room_type"):
        PmsRoomTypeNight(night=_NIGHT, room_type=" STD", free_rooms=1)
    with pytest.raises(ValueError, match="negative"):
        PmsBlockRoomType(room_type="STD", rooms=3, picked_up=-1)
    with pytest.raises(ValueError, match="departure"):
        PmsBlock("A1", _NIGHT, _NIGHT - timedelta(1), "DEF", None, (_block("A1").room_types))
    with pytest.raises(ValueError, match="room types"):
        PmsBlock("A1", _NIGHT, _NIGHT, "DEF", None, ())
    with pytest.raises(ValueError, match="repeats"):
        PmsBlockSnapshot(source_id=uuid.uuid4(), taken_at=_at(), blocks=(_block("A"), _block("A")))
    with pytest.raises(ValueError, match="first day"):
        PmsProductionRow(_NIGHT, "GRP", "TA", None, 1, Decimal(1))
    with pytest.raises(ValueError, match="company"):
        _revenue("GRP", "TA", " ", 1, "1")
    with pytest.raises(ValueError, match="repeat"):
        PmsProduction(taken_at=_at(), rows=(_revenue("G", "T", None, 1, "1"),) * 2)
