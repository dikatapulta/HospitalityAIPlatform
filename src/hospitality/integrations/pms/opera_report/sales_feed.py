"""Отчёты Opera для «Продаж» (spec 0100 §2): файл → строки таблицы и строки → типы порта.

Приём — `OperaReportPmsAdapter.accept_sales_report` (`adapter.py`): тот же ход, что у свободных
номеров — разбор, повтор того же файла в пределах `DUPLICATE_WINDOW`, иначе замена целиком
и новый `source_id`. Хранится в `pms_sales_feeds` строкой на вид файла; снимок «кто в доме»,
свободные номера и заезды эти файлы не трогают, а те — их.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from hospitality.integrations.pms.opera_report.parse_production import parse_production
from hospitality.integrations.pms.opera_report.parse_sales import (
    parse_availability_by_type,
    parse_blocks,
)
from hospitality.integrations.pms.opera_report.sales_models import PmsSalesFeed, SalesReport
from hospitality.shared.db import session_scope
from hospitality.shared.ports.pms_sales import (
    PmsBlock,
    PmsBlockRoomType,
    PmsBlockSnapshot,
    PmsProduction,
    PmsProductionRow,
    PmsRoomTypeNight,
    PmsTypeAvailability,
)
from hospitality.shared.tenancy import tenant_context


def parse_sales_report(report: SalesReport, body: bytes) -> tuple[list[dict[str, Any]], int]:
    """Строки файла вида `report` для `pms_sales_feeds.rows` и число строк данных файла.

    У наличия — пар «ночь × категория», у блоков — пар «блок × категория», у выручки — строк
    «месяц × сегмент × источник × компания».
    Не по контракту — `ReportRejectedError`.
    """
    if report is SalesReport.AVAILABILITY_BY_TYPE:
        nights = parse_availability_by_type(body)
        return [_night_to_json(night) for night in nights], len(nights)
    if report is SalesReport.PRODUCTION:
        production = parse_production(body)
        return [_production_to_json(row) for row in production], len(production)
    blocks = parse_blocks(body)
    return [_block_to_json(block) for block in blocks], sum(len(b.room_types) for b in blocks)


async def load_type_availability(tenant_id: uuid.UUID) -> PmsTypeAvailability | None:
    feed = await _feed(tenant_id, SalesReport.AVAILABILITY_BY_TYPE)
    if feed is None:
        return None
    return PmsTypeAvailability(
        taken_at=feed.taken_at, rows=tuple(_night_from_json(row) for row in feed.rows)
    )


async def load_blocks(tenant_id: uuid.UUID) -> PmsBlockSnapshot | None:
    feed = await _feed(tenant_id, SalesReport.BLOCKS)
    if feed is None:
        return None
    return PmsBlockSnapshot(
        source_id=feed.source_id,
        taken_at=feed.taken_at,
        blocks=tuple(_block_from_json(block) for block in feed.rows),
    )


async def load_production(tenant_id: uuid.UUID) -> PmsProduction | None:
    feed = await _feed(tenant_id, SalesReport.PRODUCTION)
    if feed is None:
        return None
    return PmsProduction(
        taken_at=feed.taken_at, rows=tuple(_production_from_json(row) for row in feed.rows)
    )


async def _feed(tenant_id: uuid.UUID, report: SalesReport) -> PmsSalesFeed | None:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return await session.get(PmsSalesFeed, (tenant_id, report.value))


def _night_to_json(night: PmsRoomTypeNight) -> dict[str, Any]:
    return {
        "night": night.night.isoformat(),
        "room_type": night.room_type,
        "free_rooms": night.free_rooms,
    }


def _night_from_json(row: dict[str, Any]) -> PmsRoomTypeNight:
    return PmsRoomTypeNight(
        night=date.fromisoformat(row["night"]),
        room_type=row["room_type"],
        free_rooms=row["free_rooms"],
    )


def _block_to_json(block: PmsBlock) -> dict[str, Any]:
    return {
        "block_code": block.block_code,
        "arrival": block.arrival.isoformat(),
        "departure": block.departure.isoformat(),
        "status": block.status,
        "cutoff": block.cutoff.isoformat() if block.cutoff is not None else None,
        "room_types": [
            {
                "room_type": item.room_type,
                "rooms": item.rooms,
                "picked_up": item.picked_up,
                "arrived": item.arrived,
                "cancelled": item.cancelled,
            }
            for item in block.room_types
        ],
    }


def _block_from_json(block: dict[str, Any]) -> PmsBlock:
    return PmsBlock(
        block_code=block["block_code"],
        arrival=date.fromisoformat(block["arrival"]),
        departure=date.fromisoformat(block["departure"]),
        status=block["status"],
        cutoff=date.fromisoformat(block["cutoff"]) if block["cutoff"] is not None else None,
        room_types=tuple(
            PmsBlockRoomType(
                room_type=item["room_type"],
                rooms=item["rooms"],
                picked_up=item["picked_up"],
                arrived=item["arrived"],
                cancelled=item["cancelled"],
            )
            for item in block["room_types"]
        ),
    )


def _production_to_json(row: PmsProductionRow) -> dict[str, Any]:
    return {
        "month": row.month.isoformat(),
        "segment": row.segment,
        "source": row.source,
        "company": row.company,
        "room_nights": row.room_nights,
        "revenue": str(row.revenue),
    }


def _production_from_json(row: dict[str, Any]) -> PmsProductionRow:
    return PmsProductionRow(
        month=date.fromisoformat(row["month"]),
        segment=row["segment"],
        source=row["source"],
        company=row["company"],
        room_nights=row["room_nights"],
        revenue=Decimal(row["revenue"]),
    )
