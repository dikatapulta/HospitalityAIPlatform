"""«Мои поручения» (spec 0095 §5.1, #1621): поручивший и исполнители видят свои строки цепочки
доработки с состоянием — открыто (чья очередь), исполнено (какой редакцией), снято (пропуск,
«Забрать», отзыв); посторонние и автор без поручений — ничего.
"""

from __future__ import annotations

import uuid

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import Hotel
from hospitality.modules.memos.tests.test_deposit_refund import _sent, _setup
from hospitality.modules.memos.tests.test_deposit_revisions import _task, revise
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.tenancy import tenant_context

State = memos_api.AssignmentState
Row = tuple[uuid.UUID, uuid.UUID, str, State, bool, int | None]


async def _rows(hotel: Hotel, staff: StaffContext) -> list[Row]:
    """Строки сотрудника: (поручивший, исполнитель, «Что исправить», состояние, очередь, редакция)
    — по очереди в цепочке."""
    with tenant_context(hotel.tenant_id):
        items = await memos_api.list_assignments(staff)
    return [
        (item.assigned_by_id, item.assignee_id, item.note, item.state, item.turn, item.revision)
        for item in sorted(items, key=lambda item: (item.assigned_at, item.position))
    ]


async def _has(hotel: Hotel, staff: StaffContext) -> bool:
    with tenant_context(hotel.tenant_id):
        return await memos_api.has_assignments(staff)


async def test_chain_moves_rows_from_open_to_done(hotel: Hotel) -> None:
    """Цепочка двоим: у поручившего обе строки открыты, очередь у первого; первый передал дальше —
    его строка исполнена редакцией 2, очередь у второго; второй сдал — обе исполнены. Исполнитель
    видит только свою строку; автор и посторонний — ничего, вкладки у них нет."""
    await _setup(hotel)
    a, b, out = hotel.signer_a, hotel.signer_b, hotel.outsider
    memo_id = await _sent(hotel)
    assert not await _has(hotel, a)
    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(a, memo_id, _task(b, out))

    first = (a.user_id, b.user_id, "Часть 1")
    second = (a.user_id, out.user_id, "Часть 2")
    assert await _rows(hotel, a) == [
        (*first, State.OPEN, True, None),
        (*second, State.OPEN, False, None),
    ]
    assert await _rows(hotel, b) == [(*first, State.OPEN, True, None)]
    assert await _rows(hotel, out) == [(*second, State.OPEN, False, None)]
    assert await _rows(hotel, hotel.author) == []
    assert await _rows(hotel, hotel.boss) == []
    assert (await _has(hotel, a), await _has(hotel, out)) == (True, True)
    assert not await _has(hotel, hotel.author)

    await revise(hotel, b, memo_id, base=1)
    assert await _rows(hotel, a) == [
        (*first, State.DONE, False, 2),
        (*second, State.OPEN, True, None),
    ]
    await revise(hotel, out, memo_id, base=2, body="Сумма сверена.")
    assert await _rows(hotel, a) == [
        (*first, State.DONE, False, 2),
        (*second, State.DONE, False, 3),
    ]
    with tenant_context(hotel.tenant_id):
        (item,) = await memos_api.list_assignments(out)
        card = await memos_api.get_memo(out, memo_id)
    assert (item.memo_id, item.number, item.title) == (memo_id, card.number, card.title)
    assert item.done_at is not None and item.memo_status is memos_api.MemoStatus.SIGNING


async def test_skipped_recalled_and_withdrawn_rows_are_dropped(hotel: Hotel) -> None:
    """Пропущенный, забранная доработка и отозванная записка — не исполнено и не ждёт: `dropped`;
    исполнитель видит свою строку и после этого."""
    await _setup(hotel)
    a, b, out = hotel.signer_a, hotel.signer_b, hotel.outsider
    memo_id = await _sent(hotel)
    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(a, memo_id, _task(b, out))
        await memos_api.skip_revision(a, memo_id)
    assert [(row[1], row[3], row[4]) for row in await _rows(hotel, a)] == [
        (b.user_id, State.DROPPED, False),
        (out.user_id, State.OPEN, True),
    ]
    with tenant_context(hotel.tenant_id):
        await memos_api.recall_revision(a, memo_id)
    assert {row[3] for row in await _rows(hotel, a)} == {State.DROPPED}

    with tenant_context(hotel.tenant_id):
        await memos_api.assign_revision(a, memo_id, _task(b))
        await memos_api.withdraw(hotel.author, memo_id)
    assert [row[3] for row in await _rows(hotel, b)] == [State.DROPPED, State.DROPPED]
