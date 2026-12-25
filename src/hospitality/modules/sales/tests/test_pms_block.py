"""Блок группы и свободные номера Opera рядом с запросом (spec 0100 §2, #1522): какой блок
предложить, что расходится по категориям, датам, состоянию и сроку снятия; «ночь × категория».

Порт PMS — заглушка `test_pms_reports._Reports`: модулю адаптеры не видны.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

import pytest

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (
    Hotel,
    configure,
    create,
    hotel_today,
    make_hotel,
    quote_draft,
    rooms_inquiry,
)
from hospitality.modules.sales.tests.test_pms_reports import (  # noqa: F401  (фикстура)
    _Reports,
    reports,
)
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.ports.pms_sales import (
    PmsBlock,
    PmsBlockRoomType,
    PmsBlockSnapshot,
    PmsRoomTypeNight,
    PmsTypeAvailability,
)
from hospitality.shared.tenancy import tenant_context

Kind = sales_api.BlockDifferenceKind
ROOM_TYPES = [
    {"code": "STD", "label": "Стандарт"},
    {"code": "TWN", "label": "Стандарт"},
    {"code": "LUX", "label": "Люкс"},
]
RULES: dict[str, Any] = {
    "pms_source": "opera_report",
    "pms_room_types": ROOM_TYPES,
    "pms_hold_statuses": ["DEF", "TEN"],
}
# Черновик `quote_draft`: пять ночей с заезда через 30 дней.
START = timedelta(days=30)


def _types(**rooms: int) -> tuple[PmsBlockRoomType, ...]:
    return tuple(PmsBlockRoomType(room_type=k, rooms=n, picked_up=n // 2) for k, n in rooms.items())


def _block(code: str, *, nights: int = 5, **fields: Any) -> PmsBlock:
    arrival = hotel_today() + START
    values: dict[str, Any] = {
        "block_code": code,
        "arrival": arrival,
        "departure": arrival + timedelta(days=nights),
        "status": "DEF",
        "cutoff": None,
        "room_types": _types(STD=20, TWN=10),
        **fields,
    }
    return PmsBlock(**values)


def _arrive(port: _Reports, hotel: Hotel, *blocks: PmsBlock, age: timedelta = timedelta()) -> None:
    port.blocks[hotel.tenant_id] = PmsBlockSnapshot(
        source_id=uuid.uuid4(), taken_at=utc_now() - age, blocks=blocks
    )


def _free(port: _Reports, hotel: Hotel, nights: int, **free: Sequence[int]) -> None:
    first = hotel_today() + START
    port.types[hotel.tenant_id] = PmsTypeAvailability(
        taken_at=utc_now(),
        rows=tuple(
            PmsRoomTypeNight(first + timedelta(days=i), code, free[code][i])
            for i in range(nights)
            for code in sorted(free)
        ),
    )


async def _group(hotel: Hotel, rooms: int = 30) -> uuid.UUID:
    """Группа с расчётом: 30 «Стандарт» на пять ночей."""
    group = await create(hotel, rooms_inquiry(rooms))
    with tenant_context(hotel.tenant_id):
        await sales_api.save_quote_draft(hotel.rooms, group.id, quote_draft(rooms))
    return group.id


async def _mark(hotel: Hotel, inquiry_id: uuid.UUID, code: str) -> None:
    mark = sales_api.MilestoneMark(key=sales_api.MilestoneKey.OPERA_BLOCK, value=code)
    with tenant_context(hotel.tenant_id):
        await sales_api.mark_milestone(hotel.rooms, inquiry_id, mark)


async def _check(hotel: Hotel, inquiry_id: uuid.UUID) -> sales_api.BlockCheck:
    with tenant_context(hotel.tenant_id):
        check = await sales_api.block_check(hotel.rooms, inquiry_id)
    assert check is not None
    return check


@pytest.fixture
async def opera_hotel(reports: _Reports, fake_file_storage: object) -> Hotel:
    hotel = await make_hotel("hotel-sales")
    await configure(hotel.tenant_id, **RULES)
    return hotel


async def test_blocks_on_the_same_dates_are_offered_until_one_is_marked(
    opera_hotel: Hotel, reports: _Reports
) -> None:
    hotel = opera_hotel
    mine, other = await _group(hotel), await _group(hotel)
    _arrive(
        reports,
        hotel,
        _block("NEAR", room_types=_types(STD=28)),
        _block("FAR", room_types=_types(STD=5)),
        _block("TAKEN"),
        _block("GONE", status="CXL"),
        _block("LONGER", nights=6),
    )
    await _mark(hotel, other, "taken")  # регистр кода не важен

    offered = await _check(hotel, mine)

    assert offered.code is None and offered.block is None and offered.differences == []
    assert [item.code for item in offered.candidates] == ["NEAR", "FAR"]
    await _mark(hotel, mine, "NEAR")
    marked = await _check(hotel, mine)
    assert marked.code == "NEAR" and marked.candidates == []


async def test_matching_block_has_no_differences(opera_hotel: Hotel, reports: _Reports) -> None:
    group = await _group(opera_hotel)
    _arrive(reports, opera_hotel, _block("ACME"))  # STD 20 + TWN 10 — «Стандарт» 30
    await _mark(opera_hotel, group, "acme")

    check = await _check(opera_hotel, group)

    assert check.differences == [] and check.unmatched == [] and check.rooms_compared
    assert check.block is not None
    assert (check.block.rooms, check.block.picked_up) == (30, 15)
    assert [row.room_type for row in check.block.room_types] == ["Стандарт", "Стандарт"]
    assert not check.report.stale and not check.report.training


async def test_every_difference_is_named(opera_hotel: Hotel, reports: _Reports) -> None:
    group = await _group(opera_hotel)
    today, arrival = hotel_today(), hotel_today() + START
    hold = today + timedelta(days=20)
    with tenant_context(opera_hotel.tenant_id):
        await sales_api.set_group_deadlines(
            opera_hotel.rooms, group, sales_api.GroupDeadlinesWrite(hold=hold)
        )
    cutoff = today + timedelta(days=10)
    _arrive(
        reports,
        opera_hotel,
        _block(
            "ACME", nights=4, status="CXL", cutoff=cutoff, room_types=_types(STD=28, LUX=2, SUI=1)
        ),
        age=timedelta(hours=5),
    )
    await _mark(opera_hotel, group, "ACME")

    check = await _check(opera_hotel, group)

    end = arrival + timedelta(days=4)
    found = [(d.kind, d.room_type, d.pms_rooms, d.plan_rooms) for d in check.differences]
    assert found == [
        (Kind.STATUS, None, None, None),
        (Kind.DATES, None, None, None),
        (Kind.ROOMS, "Стандарт", 28, 30),
        (Kind.ROOMS, "Люкс", 2, 0),
        (Kind.ROOMS, "SUI", 1, 0),  # кода нет в настройке — названием служит сам код
        (Kind.CUTOFF, None, None, None),
    ]
    assert check.differences[1].pms_dates == (arrival, end)
    assert check.differences[1].plan_dates == (arrival, end + timedelta(days=1))
    assert (check.differences[-1].pms_dates, check.differences[-1].plan_dates) == (
        (cutoff,),
        (hold,),
    )
    assert check.report.stale


async def test_category_without_a_code_is_compared_by_total_only(
    opera_hotel: Hotel, reports: _Reports
) -> None:
    await configure(opera_hotel.tenant_id, pms_source="opera_report")  # справочник не заполнен
    group = await _group(opera_hotel)
    await _mark(opera_hotel, group, "ACME")

    _arrive(reports, opera_hotel, _block("ACME", status="XYZ"))
    same = await _check(opera_hotel, group)
    _arrive(reports, opera_hotel, _block("ACME", room_types=_types(STD=28)))
    less = await _check(opera_hotel, group)

    # Состояния отель не назвал — что значит «XYZ», программа не гадает.
    assert same.differences == [] and same.unmatched == ["Стандарт"]
    assert [(d.room_type, d.pms_rooms, d.plan_rooms) for d in less.differences] == [(None, 28, 30)]


async def test_block_missing_from_the_report(opera_hotel: Hotel, reports: _Reports) -> None:
    group = await _group(opera_hotel)
    _arrive(reports, opera_hotel, _block("OTHER"))
    await _mark(opera_hotel, group, "ACME")

    check = await _check(opera_hotel, group)

    assert check.block is None and check.candidates == []
    assert [d.kind for d in check.differences] == [Kind.MISSING]


async def test_nothing_without_opera_report_or_for_a_finished_inquiry(
    opera_hotel: Hotel, reports: _Reports
) -> None:
    group = await _group(opera_hotel)
    booking = await create(opera_hotel, rooms_inquiry(3))
    with tenant_context(opera_hotel.tenant_id):
        assert await sales_api.block_check(opera_hotel.rooms, group) is None  # файла ещё не было
        _arrive(reports, opera_hotel, _block("ACME"))
        assert await sales_api.block_check(opera_hotel.viewer, group) is not None
        with pytest.raises(AppError) as not_group:
            await sales_api.block_check(opera_hotel.rooms, booking.id)
        with pytest.raises(AppError) as stranger:
            await sales_api.block_check(opera_hotel.events, group)
        await sales_api.change_inquiry_status(
            opera_hotel.rooms,
            group,
            sales_api.StatusChange(status=sales_api.InquiryStatus.LOST, lost_reason="price"),
        )
        assert await sales_api.block_check(opera_hotel.rooms, group) is None
    assert not_group.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
    assert stranger.value.code == sales_api.ERR_SALES_NOT_FOUND

    # Отель выключил приём Opera: последний файл с каждым днём врёт сильнее — его нет на экране.
    live = await _group(opera_hotel)
    await configure(opera_hotel.tenant_id, **{**RULES, "pms_source": "manual"})
    _free(reports, opera_hotel, 5, STD=[1] * 5)
    with tenant_context(opera_hotel.tenant_id):
        assert await sales_api.block_check(opera_hotel.rooms, live) is None
        table = await sales_api.night_table(opera_hotel.rooms, live)
    assert table.by_type is None and table.rows[0].cells[0].pms_free is None


async def _cells(hotel: Hotel, inquiry_id: uuid.UUID) -> list[tuple[int | None, bool]]:
    with tenant_context(hotel.tenant_id):
        table = await sales_api.night_table(hotel.rooms, inquiry_id)
    return [(row.cells[0].pms_free, row.cells[0].short) for row in table.rows]


async def test_night_table_shows_free_rooms_by_category(
    opera_hotel: Hotel, reports: _Reports
) -> None:
    group = await _group(opera_hotel)
    # Пять ночей расчёта, отчёт знает четыре: по пятой — «нет данных», а не ноль.
    _free(reports, opera_hotel, 4, STD=[25, 20, 10, -2], TWN=[5, 5, 5, 0], LUX=[9, 9, 9, 9])

    assert await _cells(opera_hotel, group) == [
        (30, False),
        (25, True),
        (15, True),
        (-2, True),
        (None, False),
    ]


async def test_two_lines_of_one_category_and_a_second_category(
    opera_hotel: Hotel, reports: _Reports
) -> None:
    """«Стандарт» и «стандарт» — одна категория; в ночь без люксов их всё равно видно."""
    group = await create(opera_hotel, rooms_inquiry(30))
    first = hotel_today() + START
    lines = [("Стандарт", 20, 2), ("стандарт ", 10, 2), ("Люкс", 1, 1)]
    draft = {
        "lines": [
            {
                "kind": "room",
                "room_type": name,
                "rooms": rooms,
                "check_in": first,
                "check_out": first + timedelta(days=nights),
                "price": "25000",
            }
            for name, rooms, nights in lines
        ]
    }
    with tenant_context(opera_hotel.tenant_id):
        await sales_api.save_quote_draft(
            opera_hotel.rooms, group.id, sales_api.QuoteDraftInput.model_validate(draft)
        )
    await _mark(opera_hotel, group.id, "ACME")
    _free(reports, opera_hotel, 2, STD=[3, 3], LUX=[4, 5])
    _arrive(reports, opera_hotel, _block("ACME", nights=2, room_types=_types(STD=30, LUX=1)))

    assert (await _check(opera_hotel, group.id)).differences == []
    with tenant_context(opera_hotel.tenant_id):
        table = await sales_api.night_table(opera_hotel.rooms, group.id)
    assert table.categories == ["Стандарт", "Люкс"]
    assert [[(c.needed, c.pms_free) for c in row.cells] for row in table.rows] == [
        [(30, 3), (1, 4)],
        [(30, 3), (0, 5)],
    ]


async def test_rooms_held_by_the_own_block_are_not_short(
    opera_hotel: Hotel, reports: _Reports
) -> None:
    """Номера своего блока Opera из свободных уже вычла: не хватает только сверх блока."""
    group = await _group(opera_hotel)
    _free(reports, opera_hotel, 5, STD=[2, 1, 2, 2, 2])
    await _mark(opera_hotel, group, "ACME")

    # Блока в отчёте нет — держит ли он номера, неизвестно: «не хватает» не говорим.
    _arrive(reports, opera_hotel)
    assert not any(short for _, short in await _cells(opera_hotel, group))

    _arrive(reports, opera_hotel, _block("ACME", room_types=_types(STD=28)))
    assert [short for _, short in await _cells(opera_hotel, group)] == [
        False,
        True,
        False,
        False,
        False,
    ]
    # Снятый блок номеров не держит, но и «не хватает» считать не от чего.
    _arrive(reports, opera_hotel, _block("ACME", status="CXL"))
    assert not any(short for _, short in await _cells(opera_hotel, group))


async def test_departed_group_does_not_complain_about_a_gone_block(
    opera_hotel: Hotel, reports: _Reports
) -> None:
    group = await create(opera_hotel, rooms_inquiry(20, days_ahead=0))
    yesterday: date = hotel_today() - timedelta(days=1)
    await _mark(opera_hotel, group.id, "ACME")
    _arrive(reports, opera_hotel)
    assert [d.kind for d in (await _check(opera_hotel, group.id)).differences] == [Kind.MISSING]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "hospitality.modules.sales.pms_block.hotel_today",
            lambda config: yesterday + timedelta(days=30),
        )
        assert (await _check(opera_hotel, group.id)).differences == []
