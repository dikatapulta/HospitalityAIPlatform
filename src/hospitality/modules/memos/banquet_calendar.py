"""График банкетов (spec 0117 §6, #1902): мероприятия месяца по поясу отеля — без сумм, записок и
людей.

Мероприятие попадает в график запросом, а не отметкой: утверждены три записки его последней версии.
Изменённое выпадает само, пока новые не подписаны, отменённого нет. Отель попросил показывать и «на
согласовании» — такое стоит с пометкой, если его записки хоть раз отправляли, ни по одной нет
отказа и отозваны не все три: черновик одного автора и брошенный банкет службы не ждут.

Утверждённую, но снятую с исполнения бухгалтерией записку график считает утверждённой: деньги и
сам банкет — разные вещи, а не состоится он только по «Отменить мероприятие».

Видят его люди банкетных порядков (`banquet_people`) и службы из настройки отеля. Доступа к
запискам и к карточке мероприятия график не даёт: ссылку на записку — первую на месте нынешней
версии — строка несёт только автору мероприятия, он её и так видит (#1927).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import exists, select

from hospitality.modules.memos.access import not_found
from hospitality.modules.memos.archive import local_midnight, next_month
from hospitality.modules.memos.banquet_change_schemas import CalendarBanquet
from hospitality.modules.memos.banquet_models import (
    MemoBanquet,
    MemoBanquetChange,
    MemoBanquetMemo,
)
from hospitality.modules.memos.banquet_route import banquet_people
from hospitality.modules.memos.banquet_store import banquet_event, current_places
from hospitality.modules.memos.models import Memo, MemoStatus
from hospitality.modules.memos.service import hotel_config
from hospitality.platform.memo_routes_config import BANQUET_KINDS
from hospitality.shared.db import session_scope

if TYPE_CHECKING:
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext


def sees_calendar(staff: StaffContext, config: TenantConfig) -> bool:
    """Виден ли график этому сотруднику; у отеля сняли флаг выплат или банкетных порядков нет —
    никому. Менеджер вне порядков и не из названных служб его не видит."""
    if not config.memo_payout_routes_enabled or not any(
        route.kind in BANQUET_KINDS for route in config.memo_routes
    ):
        return False
    services = set(config.memo_banquets.calendar_service_keys)
    return bool(services & staff.service_keys) or staff.user_id in banquet_people(config)


def _pending(memos: list[Memo], *, sent: bool) -> bool | None:
    """False — утверждены все три, True — на согласовании, None — в графике такому не место."""
    statuses = [memo.status for memo in memos]
    if statuses == [MemoStatus.APPROVED] * len(BANQUET_KINDS):
        return False
    if not sent or MemoStatus.REJECTED in statuses or set(statuses) == {MemoStatus.WITHDRAWN}:
        return None
    return True


async def banquet_calendar(staff: StaffContext, month: date) -> list[CalendarBanquet]:
    """Банкеты месяца, в котором стоит `month`, по порядку; график ему не виден — ERR-MEMO-001."""
    config = await hotel_config(staff.tenant_id)
    if not sees_calendar(staff, config):
        raise not_found()
    zone, first = config.tzinfo, month.replace(day=1)
    async with session_scope() as session:
        rows = await session.execute(
            select(MemoBanquet, MemoBanquetMemo, Memo)
            .join(MemoBanquetMemo, MemoBanquetMemo.banquet_id == MemoBanquet.id)
            .join(Memo, Memo.id == MemoBanquetMemo.memo_id)
            .where(
                MemoBanquet.starts_at >= local_midnight(first, zone),
                MemoBanquet.starts_at < local_midnight(next_month(first), zone),
                ~exists().where(
                    MemoBanquetChange.banquet_id == MemoBanquet.id,
                    MemoBanquetChange.version == MemoBanquet.version,
                ),
            )
            .order_by(MemoBanquet.starts_at, MemoBanquet.id, MemoBanquetMemo.created_at)
        )
        banquets: dict[uuid.UUID, MemoBanquet] = {}
        places: defaultdict[uuid.UUID, list[tuple[int, Memo]]] = defaultdict(list)
        sent: set[uuid.UUID] = set()
        for banquet, link, memo in rows:
            banquets[banquet.id] = banquet
            if memo.sent_at is not None:
                sent.add(banquet.id)
            if link.version == banquet.version:
                places[banquet.id].append((link.place, memo))
        found = []
        for banquet in banquets.values():
            current = current_places(places[banquet.id])
            memos = [current[place] for place in sorted(current)]
            pending = _pending(memos, sent=banquet.id in sent)
            if pending is None or (pending and not config.memo_banquets.calendar_shows_pending):
                continue
            own = banquet.author_id == staff.user_id
            found.append(
                CalendarBanquet(
                    event=banquet_event(banquet, zone),
                    pending=pending,
                    memo_id=memos[0].id if own else None,
                )
            )
        return found
