"""Расчёт запроса рядом с Opera: номера по ночам и категориям, перевод кодов (spec 0100 §2).

Чистые правила сверки — их делят «ночь × категория» (`group.py`) и сверка блока (`pms_block.py`).

Категория расчёта — текст отдела («Стандарт»), категория Opera — код («STD»): переводит настройка
отеля `TenantConfig.sales.pms_room_types`. Кода в настройке нет — именем считается сам код. На одну
категорию бывает несколько кодов (две кровати, одна кровать) — их числа складываются. Категория
расчёта, которой не отвечает ни один код, — «нет данных», а не ноль: по ней программа не сверяет.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.models import SalesInquiry, SalesMilestone
from hospitality.modules.sales.quote_models import SalesQuoteLine
from hospitality.modules.sales.steps import MilestoneKey
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.ports.pms_sales import PmsBlock, PmsBlockSnapshot

# Строк расчёта ещё нет: номера шапки запроса одной категорией, с Opera она не сверяется.
HEADER_CATEGORY: Final = "Номер"


@dataclass(frozen=True)
class PlanLine:
    category: str
    rooms: int
    check_in: date
    check_out: date


def plan_lines(row: SalesInquiry, lines: Sequence[SalesQuoteLine]) -> list[PlanLine]:
    """Что нужно группе: строки номеров «живой» версии, без них — шапка запроса."""
    names: dict[
        str, str
    ] = {}  # «стандарт» и «Стандарт» — одна категория, пишется как в первой строке
    plan = []
    for line in lines:
        if line.check_in is None or line.check_out is None:
            continue
        category = (line.room_type or HEADER_CATEGORY).strip()
        category = names.setdefault(_key(category), category)
        plan.append(PlanLine(category, line.rooms or 0, line.check_in, line.check_out))
    if not plan and row.check_in and row.check_out and row.rooms_count:
        plan = [PlanLine(HEADER_CATEGORY, row.rooms_count, row.check_in, row.check_out)]
    return plan


def rooms_by_night(plan: Iterable[PlanLine]) -> dict[date, dict[str, int]]:
    nights: dict[date, dict[str, int]] = {}
    for line in plan:
        day = line.check_in
        while day < line.check_out:
            cell = nights.setdefault(day, {})
            cell[line.category] = cell.get(line.category, 0) + line.rooms
            day += timedelta(days=1)
    return nights


def _key(name: str) -> str:
    return name.strip().casefold()


class RoomTypes:
    """Коды категорий Opera отеля и их названия в расчёте; `codes` — коды нынешнего файла."""

    def __init__(self, rules: SalesConfig, codes: Iterable[str]) -> None:
        self._names = {_key(item.code): item.label for item in rules.pms_room_types}
        self._in_file: defaultdict[str, set[str]] = defaultdict(set)
        for code in codes:
            self._in_file[_key(self.name(code))].add(code)
        self._known = {_key(name) for name in self._names.values()} | set(self._in_file)

    def name(self, code: str) -> str:
        return self._names.get(_key(code), code)

    def knows(self, category: str) -> bool:
        """Есть ли у категории код — в настройке отеля или в самом файле."""
        return _key(category) in self._known

    def codes_in_file(self, category: str) -> frozenset[str]:
        return frozenset(self._in_file.get(_key(category), ()))

    def same(self, category: str, code: str) -> bool:
        return _key(category) == _key(self.name(code))


def find_block(snapshot: PmsBlockSnapshot | None, code: str | None) -> PmsBlock | None:
    """Блок по коду, который вписал менеджер; регистр букв не важен."""
    if snapshot is None or code is None:
        return None
    return next((b for b in snapshot.blocks if _key(b.block_code) == _key(code)), None)


def is_hold(block: PmsBlock, rules: SalesConfig) -> bool:
    """Состояние блока снимает номера с продажи; справочник состояний — настройка отеля."""
    return _key(block.status) in {_key(status) for status in rules.pms_hold_statuses}


def same_code(one: str, other: str) -> bool:
    return _key(one) == _key(other)


async def marked_block_code(session: AsyncSession, inquiry_id: uuid.UUID) -> str | None:
    """Код блока из отметки «Придержка в Opera»; отметки нет — None."""
    return await session.scalar(
        select(SalesMilestone.value).where(
            SalesMilestone.inquiry_id == inquiry_id,
            SalesMilestone.key == MilestoneKey.OPERA_BLOCK.value,
        )
    )
