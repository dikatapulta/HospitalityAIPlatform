"""Настройка порядков выплат (spec 0117 §3, §11; #1894): схема, ключи, себя поставить нельзя, свой
порядок и свой шаг, шаг, которого ждут записки, — и карточка денежной записки рядом."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import payment
from hospitality.modules.memos.tests.conftest import Hotel
from hospitality.modules.memos.tests.payment import execution, ids, mark, refusal
from hospitality.modules.memos.tests.payout import (
    ACCRUED,
    BLANK,
    FNB,
    PAID,
    ROOMS,
    ROOMS_TITLE,
    approved,
    payroll,
    routes,
    sent,
    set_up,
)
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.memo_routes_config import (
    MAX_MEMO_ROUTES,
    MAX_ROUTE_AUTHORS,
    ExecutionChains,
    ExecutionStep,
    MemoRoute,
    MemoRouteStep,
)
from hospitality.platform.models import StaffAction, StaffActionLog
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.tenancy import tenant_context

NOT_SELF = (VALIDATION_ERROR_CODE, "not_self")


async def _config(hotel: Hotel) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, hotel.tenant_id)


def _item(route: MemoRoute, **changes: object) -> memos_api.PayoutRouteInput:
    fields: dict[str, Any] = route.model_dump(exclude={"kind"})
    return memos_api.PayoutRouteInput.model_validate({**fields, **changes})


def _steps(*steps: ExecutionStep, keys: bool = True) -> tuple[memos_api.ExecutionStepInput, ...]:
    return tuple(
        memos_api.ExecutionStepInput.model_validate(
            {**step.model_dump(), "key": step.key if keys else None}
        )
        for step in steps
    )


def _settings(
    hotel: Hotel,
    *items: memos_api.PayoutRouteInput,
    chain: tuple[memos_api.ExecutionStepInput, ...] | None = None,
) -> memos_api.PayoutRoutesInput:
    """Карточка менеджера: без `items` — оба порядка отеля, как они есть."""
    return memos_api.PayoutRoutesInput(
        routes=items or tuple(_item(route) for route in routes(hotel)),
        payroll=_steps(*payroll(hotel)) if chain is None else chain,
    )


async def _save(
    hotel: Hotel, staff: StaffContext, settings: memos_api.PayoutRoutesInput
) -> tuple[MemoRoute, ...]:
    with tenant_context(hotel.tenant_id):
        return (await memos_api.save_payout_routes(staff, settings))[0]


async def _refused(
    hotel: Hotel, staff: StaffContext, settings: memos_api.PayoutRoutesInput
) -> tuple[str, str]:
    return await refusal(hotel, memos_api.save_payout_routes(staff, settings))


def test_schema_knows_what_a_payout_route_is() -> None:
    """У выплаты заголовок, заготовка и авторы обязательны, у денежной записки их нет; авторов не
    больше предела и каждый один раз; заголовок — одной строкой."""
    step = {"title": "Шаг", "people_ids": [str(uuid.uuid4())]}
    author = str(uuid.uuid4())
    good: dict[str, Any] = {
        "key": "r1",
        "kind": "payout",
        "steps": [step],
        "title": ROOMS_TITLE,
        "body": BLANK,
        "author_ids": [author],
    }
    MemoRoute.model_validate(good)
    crowd = [str(uuid.uuid4()) for _ in range(MAX_ROUTE_AUTHORS + 1)]
    changes: tuple[dict[str, Any], ...] = (
        {"title": None},
        {"body": None},
        {"author_ids": []},
        {"author_ids": [author, author]},
        {"author_ids": crowd},
        {"title": "Доплаты\nТестову"},
        {"title": "Д" * 81},
        {"kind": "payment"},
        {"kind": "banquet"},
    )
    for wrong in changes:
        with pytest.raises(ValidationError):
            MemoRoute.model_validate({**good, **wrong})
    with pytest.raises(ValidationError):  # документ — ровно у одного шага и у выплаты
        ExecutionChains.model_validate({"payroll": [{"key": "a", **step}]})
    order = {"key": "a", "document": "cash_order", **step}
    with pytest.raises(ValidationError):  # ключ шага — один на все цепочки
        ExecutionChains.model_validate({"cash": [order], "payroll": [order]})


async def test_manager_saves_every_route_and_keeps_the_keys(hotel: Hotel) -> None:
    """Новые порядки и шаги получают ключи, второе сохранение прежних не заводит заново; порядок и
    цепочки денежной записки остаются как были — и наоборот."""
    await payment.set_up(hotel, memo_payout_routes_enabled=True)
    before = await _config(hotel)
    new = tuple(_item(route, key=None) for route in routes(hotel))
    first = await _save(
        hotel, hotel.author, _settings(hotel, *new, chain=_steps(*payroll(hotel), keys=False))
    )
    saved = await _config(hotel)
    assert saved.memo_routes == (*before.memo_routes, *first)
    chains = saved.memo_execution_chains
    assert (chains.cash, chains.invoice) == (
        before.memo_execution_chains.cash,
        before.memo_execution_chains.invoice,
    )
    assert [step.title for step in chains.payroll] == ["Бухгалтер расчётов", "Касса"]
    keys = {route.key for route in first} | {step.key for step in chains.payroll}
    assert len(keys) == 4 and not keys & {ROOMS, FNB, "accrual", "till"}

    # Убрали второй порядок, первый переименовали; чужой ключ прежним порядком не становится.
    kept = _item(first[0], title="Доплаты")
    stranger = _item(first[1], key="payment")
    again = await _save(
        hotel, hotel.author, _settings(hotel, kept, stranger, chain=_steps(*chains.payroll))
    )
    assert again[0].key == first[0].key and again[0].title == "Доплаты"
    assert again[1].key not in {"payment", first[1].key}

    money = memos_api.PaymentRouteInput(
        steps=(MemoRouteStep(title="Главбух", people_ids=ids(hotel.boss)),),
        cash=_steps(*chains.cash),
        invoice=_steps(*chains.invoice),
    )
    with tenant_context(hotel.tenant_id):
        await memos_api.save_payment_route(hotel.author, money)
        async with session_scope() as session:
            actions = list(await session.scalars(select(StaffActionLog.action)))
    after = await _config(hotel)
    assert after.memo_routes[1:] == again
    assert after.memo_execution_chains.payroll == chains.payroll
    assert actions.count(StaffAction.MEMO_ROUTES_SAVED) == 3
    # Все порядки можно убрать: цепочка остаётся ждать следующих.
    with tenant_context(hotel.tenant_id):
        settings = memos_api.PayoutRoutesInput(routes=(), payroll=_steps(*chains.payroll))
        assert await memos_api.save_payout_routes(hotel.author, settings) == ((), chains.payroll)


async def test_manager_opens_nobodys_payouts_to_himself(hotel: Hotel) -> None:
    """Себя — ни на подпись, ни в исполнители, ни в новый порядок; подавать выплату — можно. В
    порядке, который он подписывает, новых авторов добавляет другой: их записки открылись бы ему."""
    await set_up(hotel)
    me = hotel.other_manager  # главный бухгалтер в обоих порядках — поставил другой
    [rooms, fnb] = routes(hotel)
    twice = (*rooms.steps[:3], MemoRouteStep(title="Кадры", people_ids=ids(hotel.outsider, me)))
    own_new = _item(rooms, key=None, title="Ещё порядок")
    accrual, till = payroll(hotel)
    mine = accrual.model_copy(update={"people_ids": ids(hotel.signer_b, me)})
    for wrong in (
        _settings(hotel, _item(rooms), _item(fnb), own_new),
        _settings(hotel, chain=_steps(mine, till)),
    ):
        assert await _refused(hotel, me, wrong) == NOT_SELF
    free = rooms.model_copy(update={"steps": rooms.steps[:3]})
    await set_up(hotel, memo_routes=(free, fnb))
    joined = _settings(hotel, _item(rooms, steps=twice), _item(fnb))
    assert await _refused(hotel, me, joined) == NOT_SELF
    # Содержимое одного порядка под ключом другого, где он не стоял, — тоже «поставил себя».
    swapped = _settings(hotel, _item(free, key=FNB), _item(fnb, key=ROOMS))
    assert await _refused(hotel, me, swapped) == NOT_SELF

    await set_up(hotel)
    widened = _settings(hotel, _item(rooms, author_ids=ids(hotel.author, hotel.senior)), _item(fnb))
    refused = await _refused(hotel, me, widened)
    assert refused == (VALIDATION_ERROR_CODE, "own_route")
    await _save(hotel, hotel.author, widened)  # другой — может
    # Остальное в своём порядке — его правки: название, соседние шаги, убрать автора.
    narrowed = _item(rooms, title="Доплаты", steps=(rooms.steps[0], rooms.steps[3]))
    assert (await _save(hotel, me, _settings(hotel, narrowed, _item(fnb))))[0].title == "Доплаты"
    # Подавать сам — может: свою записку автор и так видит. В порядке, где он не подписывает.
    await set_up(hotel, memo_routes=(free, fnb))
    author = _item(free, author_ids=ids(hotel.author, me))
    assert (
        me.user_id in (await _save(hotel, me, _settings(hotel, author, _item(fnb))))[0].author_ids
    )


async def test_own_step_of_the_payroll_chain(hotel: Hotel) -> None:
    """Шаг выплаты, где менеджера поставил другой: документ и цепочку на нём меняет тоже другой."""
    me = hotel.other_manager
    accrual, till = payroll(hotel)
    accrual = accrual.model_copy(update={"people_ids": ids(me)})
    await set_up(hotel, memo_execution_chains=ExecutionChains(payroll=(accrual, till)))
    order = till.document
    moved = (
        accrual.model_copy(update={"document": order}),
        till.model_copy(update={"document": None}),
    )
    wrong = _settings(hotel, chain=_steps(*moved))
    assert await _refused(hotel, me, wrong) == (VALIDATION_ERROR_CODE, "own_step")
    money = memos_api.PaymentRouteInput(
        steps=(MemoRouteStep(title="Главбух", people_ids=ids(hotel.boss)),),
        cash=_steps(accrual.model_copy(update={"document": order})),
        invoice=_steps(till, keys=False),
    )
    # Тот же шаг в карточке денежной записки: ключ занят цепочкой выплат.
    call = memos_api.save_payment_route(me, money)
    assert await refusal(hotel, call) == (VALIDATION_ERROR_CODE, "invalid")
    await _save(hotel, me, _settings(hotel, chain=_steps(accrual, till)))


async def test_payroll_step_somebody_waits_for_stays(hotel: Hotel) -> None:
    """Касса ещё впереди и у записки на подписи, и у начисленной: удалить нельзя, названо число.
    Сам порядок убрать можно — записки идут по снимку."""
    await set_up(hotel)
    await sent(hotel)
    memo_id = await approved(hotel, FNB, hotel.signer_b)
    await mark(hotel, hotel.signer_b, memo_id, ACCRUED)
    accrual, till = payroll(hotel)
    merged = _steps(accrual.model_copy(update={"document": till.document}))
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as error:
        await memos_api.save_payout_routes(hotel.boss, _settings(hotel, chain=merged))
    assert error.value.details == [{"field": "till", "reason": "step_in_use", "count": 2}]
    await _save(hotel, hotel.boss, _settings(hotel, _item(routes(hotel)[0])))
    await mark(hotel, hotel.outsider, memo_id, PAID)
    done = await execution(hotel, memo_id, hotel.signer_b)
    assert done.state is memos_api.ExecutionState.DONE


async def test_departed_person_blocks_only_the_card_that_names_him(hotel: Hotel) -> None:
    """Ушёл автор, подписант или исполнитель выплаты — не сохраняется карточка выплат, а карточка
    денежной записки, где его нет, сохраняется; и наоборот."""
    await payment.set_up(
        hotel,
        memo_payout_routes_enabled=True,
        memo_routes=(payment.route((payment.CHIEF, (hotel.boss,))), *routes(hotel)),
        memo_execution_chains=payment.chains(
            hotel, cashiers=(hotel.boss,), report=(hotel.boss,)
        ).model_copy(update={"payroll": payroll(hotel)}),
    )
    chains = (await _config(hotel)).memo_execution_chains
    money = memos_api.PaymentRouteInput(
        steps=(MemoRouteStep(title="Главбух", people_ids=ids(hotel.boss)),),
        cash=_steps(*chains.cash),
        invoice=_steps(*chains.invoice),
    )
    await deactivate_member(
        hotel.outsider.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id
    )
    departed = (VALIDATION_ERROR_CODE, "not_a_member")
    assert await _refused(hotel, hotel.author, _settings(hotel)) == departed
    with tenant_context(hotel.tenant_id):
        await memos_api.save_payment_route(hotel.author, money)
    rooms = _item(routes(hotel)[0], author_ids=ids(hotel.outsider))
    accrual, till = payroll(hotel)
    here = _steps(accrual, till.model_copy(update={"people_ids": ids(hotel.signer_a)}))
    assert await _refused(hotel, hotel.author, _settings(hotel, rooms, chain=here)) == departed
    await _save(hotel, hotel.author, _settings(hotel, _item(routes(hotel)[0]), chain=here))


async def test_ten_routes_with_the_payment_one(hotel: Hotel) -> None:
    """Предел — на все порядки отеля вместе, отказ — при сохранении."""
    await payment.set_up(hotel, memo_payout_routes_enabled=True)
    one = _item(routes(hotel)[0], key=None)
    chain = _steps(*payroll(hotel), keys=False)
    full = _settings(hotel, *[one] * MAX_MEMO_ROUTES, chain=chain)
    assert await _refused(hotel, hotel.author, full) == (VALIDATION_ERROR_CODE, "invalid")
    assert len(await _save(hotel, hotel.author, _settings(hotel, *[one] * 9, chain=chain))) == 9
