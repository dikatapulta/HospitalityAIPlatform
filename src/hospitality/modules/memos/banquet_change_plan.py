"""Что сделает «Изменить» или «Отменить мероприятие» (spec 0117 §6, #1902): право, запреты и судьба
каждой записки нынешней версии — отозвать, снять с исполнения или не трогать. Одно и то же до окна
подтверждения и под блокировкой после него; выполняет `banquet_changing.py`.

Предмет подтверждения (`MarkEvent`) — мероприятие: закрываемая версия, хэш новых данных или причины
и по строке на каждую закрываемую записку. Подпись, пришедшая тем временем, его не меняет, а
последняя подпись, возврат, отказ и «Исполнено» — меняют.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    ack_ids,
    ack_rows,
    invalid_input,
    not_found,
    signature_rows,
    wrong_state,
)
from hospitality.modules.memos.attachments import (
    check_unsent_room,
    latest_attachment_rows,
    memo_attachments,
)
from hospitality.modules.memos.banquet_change_schemas import BanquetIntent, ChangeBanquetIntent
from hospitality.modules.memos.banquet_closing import change_parts
from hospitality.modules.memos.banquet_models import MemoBanquet
from hospitality.modules.memos.banquet_route import banquet_routes, runs_banquets
from hospitality.modules.memos.banquet_schemas import BanquetInput
from hospitality.modules.memos.banquet_standards import active_standards
from hospitality.modules.memos.banquet_store import (
    banquet_event,
    banquet_link,
    closing_change,
    linked_banquet,
    version_memos,
)
from hospitality.modules.memos.banquets import check_standards, event_start
from hospitality.modules.memos.codec import (
    ACTION_BANQUET_CANCEL,
    ACTION_BANQUET_CHANGE,
    ACTION_DONE,
    subject,
)
from hospitality.modules.memos.deposit import masked
from hospitality.modules.memos.editions import Frame, editions, revision_rows
from hospitality.modules.memos.execution_models import ExecutionKind
from hospitality.modules.memos.execution_schemas import ExecutionStepRecord, MarkEvent
from hospitality.modules.memos.execution_state import (
    Progress,
    execution_rows,
    mark_parts,
    progress,
)
from hospitality.modules.memos.models import Memo, MemoAttachment, MemoStatus
from hospitality.modules.memos.route import route_of

if TYPE_CHECKING:
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.memo_routes_config import MemoRoute, MemoRouteKind
    from hospitality.platform.staff_auth import StaffContext

# Причина снятия с исполнения, когда мероприятие изменили: у отмены её пишет автор.
CHANGED_REASON: Final = "мероприятие изменили, вместо этой записки будет новая"
_UNDECIDED: Final = (
    MemoStatus.DRAFT,
    MemoStatus.SIGNING,
    MemoStatus.QUESTION,
    MemoStatus.REVISING,
)


@dataclass(frozen=True)
class TakeOff:
    """Снятие согласованной записки: где стоит исполнение, номер отметки и строка подтверждения."""

    state: Progress
    step: ExecutionStepRecord
    seq: int
    line: str


@dataclass(frozen=True)
class ChangePlan:
    banquet: MemoBanquet
    places: Mapping[int, Memo]
    withdrawn: list[Memo]
    taken_off: dict[uuid.UUID, TakeOff]
    attached: dict[int, list[MemoAttachment]]  # у изменения: файлы записок по местам
    event: MarkEvent
    routes: Mapping[MemoRouteKind, MemoRoute] | None  # у отмены — None: новых записок нет

    def attached_ids(self) -> set[uuid.UUID]:
        return {row.id for rows in self.attached.values() for row in rows}


async def _own_banquet(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, *, lock: bool
) -> MemoBanquet:
    """Мероприятие записки — его автору; страница открыта на прежней версии или мероприятие уже
    отменено — ERR-MEMO-002."""
    banquet = await linked_banquet(session, memo_id, lock=lock)
    link = await banquet_link(session, memo_id)
    if banquet is None or link is None or banquet.author_id != staff.user_id:
        raise not_found()
    if (
        link.version != banquet.version
        or await closing_change(session, banquet.id, banquet.version) is not None
    ):
        raise wrong_state()
    return banquet


async def _taken_off(
    session: AsyncSession, memo: Memo, state: Progress, step: ExecutionStepRecord, reason: str
) -> TakeOff:
    acks = ack_ids(await ack_rows(session, memo.id))
    route = route_of(await signature_rows(session, memo.id))
    frame = Frame(route, acks, await memo_attachments(session, memo))
    seq = max((row.seq for row in state.rows), default=0) + 1
    parts = mark_parts(step.key, ExecutionKind.CANCELLED, None, reason, seq)
    chain = editions(memo, frame, (await revision_rows(session, [memo.id]))[memo.id])
    own = subject(memo, ACTION_DONE, chain[-1].hash, *parts)
    return TakeOff(state, step, seq, MarkEvent.line(own))


def _what(intent: BanquetIntent) -> list[str]:
    """Что подтверждает автор словами мероприятия: новые данные целиком или причина отмены."""
    if not isinstance(intent, ChangeBanquetIntent):
        return [intent.reason]
    data = intent.event
    return [
        data.title,
        data.day.isoformat(),
        f"{data.start:%H:%M}",
        data.hall,
        str(data.guests),
        str(data.amount),
        data.amount_base.value,
        data.supply_method.value,
    ]


async def _check_change(
    session: AsyncSession,
    staff: StaffContext,
    config: TenantConfig,
    banquet: MemoBanquet,
    data: BanquetInput,
    *,
    dead: bool,
) -> Mapping[MemoRouteKind, MemoRoute]:
    """Порядки новых записок. Порядков больше нет или автор банкеты не ведёт —
    `route_not_configured`; стандарт — `check_standards`; данные те же — `unchanged`: подписанные
    записки сняли бы зря. По отказу или снятию бухгалтерией (`dead`) те же данные подают заново."""
    routes = banquet_routes(config)
    if routes is None or not runs_banquets(config, staff.user_id):
        raise invalid_input("route", "route_not_configured")
    check_standards(await active_standards(session), data.amount_base)
    same = (
        banquet_event(banquet, config.tzinfo).title == masked(data.title)
        and banquet.starts_at == event_start(data, config.tzinfo)
        and (banquet.hall, banquet.guests) == (masked(data.hall), data.guests)
        and (banquet.amount, banquet.amount_base) == (data.amount, data.amount_base.value)
        and banquet.supply_method == data.supply_method.value
    )
    if same and not dead:
        raise invalid_input("event", "unchanged")
    return routes


async def plan_change(
    session: AsyncSession,
    staff: StaffContext,
    memo_id: uuid.UUID,
    intent: BanquetIntent,
    config: TenantConfig,
    *,
    lock: bool = False,
) -> ChangePlan:
    """Право, деньги и новые данные — и что станет с каждой запиской. С `lock` — под блокировкой
    мероприятия и всех записок версии."""
    banquet = await _own_banquet(session, staff, memo_id, lock=lock)
    places = await version_memos(session, banquet.id, banquet.version, lock=lock)
    marks = await execution_rows(session, [memo.id for memo in places.values()])
    changing = isinstance(intent, ChangeBanquetIntent)
    reason = CHANGED_REASON if isinstance(intent, ChangeBanquetIntent) else intent.reason
    withdrawn = [memo for memo in places.values() if memo.status in _UNDECIDED]
    taken_off: dict[uuid.UUID, TakeOff] = {}
    dead = any(memo.status is MemoStatus.REJECTED for memo in places.values())
    for memo in places.values():
        state = progress(memo, marks[memo.id])
        if state is None:
            continue
        if state.cancelled:
            dead = True
            continue
        if state.paid or state.open_step is None:
            raise invalid_input("banquet", "payout_done")
        taken_off[memo.id] = await _taken_off(session, memo, state, state.open_step, reason)
    routes = None
    attached: dict[int, list[MemoAttachment]] = {}
    if isinstance(intent, ChangeBanquetIntent):
        routes = await _check_change(session, staff, config, banquet, intent.event, dead=dead)
        files = await latest_attachment_rows(session, [memo.id for memo in places.values()])
        attached = {place: files[memo.id] for place, memo in places.items() if files[memo.id]}
        # Без блокировки черновиков автора: потолок — о месте на диске, а порядок блокировок здесь
        # уже занят записками мероприятия. Файлы неотправленных черновиков уходят вместе с их
        # отзывом (`banquet_changing.py`): их копии места не прибавляют.
        size = sum(
            row.size_bytes
            for place, rows in attached.items()
            if places[place].sent_at is not None
            for row in rows
        )
        await check_unsent_room(session, staff, size, lock=False)
    event = MarkEvent(
        id=banquet.id,
        action=ACTION_BANQUET_CHANGE if changing else ACTION_BANQUET_CANCEL,
        parts=(
            *change_parts(banquet.version, *_what(intent)),
            *(f"{memo.id}:{MemoStatus.WITHDRAWN.value}" for memo in withdrawn),
            *(item.line for item in taken_off.values()),
        ),
    )
    return ChangePlan(banquet, places, withdrawn, taken_off, attached, event, routes)
