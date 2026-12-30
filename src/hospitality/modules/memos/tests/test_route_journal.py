"""«Было → стало» порядков записок в журнале (spec 0117 §3, #1917): чьё место изменилось и на какое;
смена без людей; прежняя настройка строк не пишет."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.route_journal import route_changes
from hospitality.modules.memos.tests import banquet, payout
from hospitality.modules.memos.tests.banquet import SERVICE, TITLES, config_of
from hospitality.modules.memos.tests.conftest import Hotel
from hospitality.modules.memos.tests.payment import CHIEF, chains, ids, set_up
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_routes_config import (
    MAX_CHAIN_STEPS,
    ExecutionChains,
    ExecutionDocument,
    ExecutionStep,
    MemoBanquetSettings,
    MemoRouteStep,
)
from hospitality.platform.models import MAX_DISPLAY_NAME_CHARS, StaffAction, StaffActionLog
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import session_scope
from hospitality.shared.tenancy import tenant_context

Change = tuple[uuid.UUID | None, str | None, str | None]


def _payment(hotel: Hotel, cashier: StaffContext, title: str) -> memos_api.PaymentRouteInput:
    rows = [
        memos_api.ExecutionStepInput(**step.model_dump())
        for step in chains(hotel, cashiers=(cashier,)).steps()
    ]
    rows[0] = rows[0].model_copy(update={"title": title})
    return memos_api.PaymentRouteInput(
        steps=(MemoRouteStep(title=CHIEF, people_ids=ids(hotel.boss)),),
        cash=tuple(rows[:2]),
        invoice=tuple(rows[2:]),
    )


async def _journal(hotel: Hotel) -> list[tuple[str | None, Change]]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            rows = await session.scalars(
                select(StaffActionLog)
                .where(StaffActionLog.action == StaffAction.MEMO_ROUTES_SAVED)
                .order_by(StaffActionLog.occurred_at)
            )
            return [
                (row.actor_login, (row.subject_user_id, row.subject_name, row.subject_name_to))
                for row in rows
            ]


def _changes(before: TenantConfig, after: TenantConfig) -> list[Change]:
    return [
        (row.subject_user_id, row.subject_name, row.subject_name_to)
        for row in route_changes(before, after)
    ]


async def test_swap_there_and_back_names_both_people(hotel: Hotel) -> None:
    """Кассира заменили и вернули: журнал называет, кто стоял между правками, и кто правил."""
    await set_up(hotel, memo_execution_chains=chains(hotel, cashiers=(hotel.outsider,)))
    other, cashier = hotel.signer_a, hotel.outsider
    place = "Исполнение «Наличные» — 1. Касса (расходный кассовый ордер)"
    with tenant_context(hotel.tenant_id):
        for who in (other, cashier):
            await memos_api.save_payment_route(hotel.other_manager, _payment(hotel, who, "Касса"))
        await memos_api.save_payment_route(hotel.boss, _payment(hotel, cashier, "Касса"))
    by = hotel.other_manager.actor().login
    assert by is not None
    assert await _journal(hotel) == [
        (by, (cashier.user_id, place, "нет")),
        (by, (other.user_id, "нет", place)),
        (by, (other.user_id, place, "нет")),
        (by, (cashier.user_id, "нет", place)),
    ]  # третье сохранение ничего не меняет — строки нет


async def test_person_without_account_does_not_block_the_fix(hotel: Hotel) -> None:
    """В настройку вписали id, которого в базе нет: менеджер его убирает, строка — без человека."""
    [cash, report] = chains(hotel).cash
    typo = cash.model_copy(update={"people_ids": (uuid.uuid4(),)})
    await set_up(
        hotel, memo_execution_chains=chains(hotel).model_copy(update={"cash": (typo, report)})
    )
    with tenant_context(hotel.tenant_id):
        await memos_api.save_payment_route(hotel.boss, _payment(hotel, hotel.outsider, "Касса № 2"))
    assert [change for _, change in await _journal(hotel)] == [
        (None, "Исполнение «Наличные» — 1. Касса (расходный кассовый ордер)", "нет"),
        (
            hotel.outsider.user_id,
            "нет",
            "Исполнение «Наличные» — 1. Касса № 2 (расходный кассовый ордер)",
        ),
    ]


async def test_every_part_of_the_routes_is_seen(hotel: Hotel) -> None:
    """Порядок выплаты, кто подаёт и ведёт, кто утверждает стандарт, порядок шагов, документ,
    заготовка и график — каждая перемена своей строкой; перемен нет — строк нет."""
    await payout.set_up(
        hotel,
        memo_routes=(*payout.routes(hotel)[:1], *banquet.routes(hotel)),
        memo_banquets=MemoBanquetSettings(
            author_ids=ids(hotel.author), standard_approver_id=hotel.boss.user_id
        ),
    )
    before = await config_of(hotel)
    assert _changes(before, before) == []

    [rooms, *banquets] = before.memo_routes
    bonus = f"Выплата «{payout.ROOMS_TITLE}»"
    head, deputy, *tail = rooms.steps

    def with_rooms(**fields: object) -> TenantConfig:
        route = rooms.model_copy(update=fields)
        return before.model_copy(update={"memo_routes": (route, *banquets)})

    assert _changes(before, with_rooms(steps=(deputy, head, *tail))) == [
        (hotel.senior.user_id, f"{bonus} — 1. Отдел кадров", f"{bonus} — 2. Отдел кадров"),
        (hotel.signer_a.user_id, f"{bonus} — 2. Заместитель", f"{bonus} — 1. Заместитель"),
    ]
    assert _changes(before, with_rooms(author_ids=ids(hotel.outsider))) == [
        (hotel.author.user_id, f"{bonus} — подаёт", "нет"),
        (hotel.outsider.user_id, "нет", f"{bonus} — подаёт"),
    ]
    assert _changes(before, with_rooms(body="Другая заготовка")) == [
        (None, None, f"{bonus} — заготовка текста")
    ]
    removed = before.model_copy(update={"memo_routes": tuple(banquets)})
    assert [row[2] for row in _changes(before, removed)] == ["нет"] * 5  # четверо и кто подаёт

    settings = before.memo_banquets.model_copy(
        update={
            "author_ids": ids(hotel.author, hotel.senior),
            "standard_approver_id": hotel.other_manager.user_id,
            "calendar_shows_pending": True,
        }
    )
    assert _changes(before, before.model_copy(update={"memo_banquets": settings})) == [
        (hotel.boss.user_id, "Банкеты — утверждает стандарт", "нет"),
        (hotel.senior.user_id, "нет", "Банкеты — ведёт"),
        (hotel.other_manager.user_id, "нет", "Банкеты — утверждает стандарт"),
        (None, None, "Банкеты — кому и что показывает график"),
    ]
    service = banquets[0]
    assert service.kind is SERVICE
    step = service.steps[0].model_copy(update={"people_ids": ids(hotel.outsider)})
    swapped = service.model_copy(update={"steps": (step, *service.steps[1:])})
    routes = (rooms, swapped, *banquets[1:])
    assert _changes(before, before.model_copy(update={"memo_routes": routes})) == [
        (hotel.signer_a.user_id, f"Банкет «{TITLES[SERVICE]}» — 1. Администратор", "нет"),
        (hotel.outsider.user_id, "нет", f"Банкет «{TITLES[SERVICE]}» — 1. Администратор"),
    ]


async def test_long_titles_fit_and_a_new_key_leaves_a_row(hotel: Hotel) -> None:
    """Названия шагов длиннее колонки правку не роняют; тот же шаг под новым ключом — пустая
    строка: люди и места прежние, но настройка другая."""

    def chain(prefix: str, people: tuple[uuid.UUID, ...]) -> ExecutionChains:
        return ExecutionChains(
            payroll=tuple(
                ExecutionStep(
                    key=f"{prefix}{n}",
                    title="Ш" * 60,
                    people_ids=people,
                    document=None if n else ExecutionDocument.CASH_ORDER,
                )
                for n in range(MAX_CHAIN_STEPS)
            )
        )

    await set_up(hotel, memo_execution_chains=chain("a", ids(hotel.outsider)))
    before = await config_of(hotel)
    moved = before.model_copy(
        update={"memo_execution_chains": chain("a", ids(hotel.outsider, hotel.senior))}
    )
    [(who, was, now)] = _changes(before, moved)
    assert (who, was) == (hotel.senior.user_id, "нет")
    assert now is not None and len(now) == MAX_DISPLAY_NAME_CHARS and now.endswith("…")
    renewed = before.model_copy(update={"memo_execution_chains": chain("b", ids(hotel.outsider))})
    assert _changes(before, renewed) == [(None, None, None)]
