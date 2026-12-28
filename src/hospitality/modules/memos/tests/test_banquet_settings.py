"""Настройка порядков банкета (spec 0117 §3, §11; #1897): три порядка разом, себя поставить нельзя
ни на шаг, ни утверждать стандарт, соседние карточки не трогаются."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import banquet, payment, payout
from hospitality.modules.memos.tests.banquet import (
    KITCHEN,
    SERVICE,
    SUPPLY,
    TITLES,
    config_of,
    configured,
    routes,
)
from hospitality.modules.memos.tests.conftest import Hotel, act
from hospitality.modules.memos.tests.payment import ids, refusal
from hospitality.platform.memo_routes_config import (
    ExecutionStep,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
)
from hospitality.platform.models import StaffAction, StaffActionLog
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.tenancy import tenant_context

NOT_SELF = (VALIDATION_ERROR_CODE, "not_self")


def _settings(hotel: Hotel, *items: MemoRoute, **changes: object) -> memos_api.BanquetRoutesInput:
    """Карточка менеджера: без `items` — три порядка отеля, как они есть."""
    rows: list[dict[str, Any]] = [
        route.model_dump(include={"kind", "title", "body", "steps"})
        for route in items or routes(hotel)
    ]
    return memos_api.BanquetRoutesInput.model_validate(
        {
            "routes": rows,
            "author_ids": ids(hotel.author),
            "standard_approver_id": hotel.boss.user_id,
            **changes,
        }
    )


async def _save(hotel: Hotel, staff: StaffContext, settings: memos_api.BanquetRoutesInput) -> None:
    with tenant_context(hotel.tenant_id):
        await memos_api.save_banquet_routes(staff, settings)


async def _refused(
    hotel: Hotel, staff: StaffContext, settings: memos_api.BanquetRoutesInput
) -> tuple[str, str]:
    return await refusal(hotel, memos_api.save_banquet_routes(staff, settings))


async def test_three_routes_at_once(hotel: Hotel) -> None:
    """Двух порядков или двух одинаковых карточка не примет; заголовок и заготовка обязательны, а
    авторы — общие, у порядка их нет."""
    service, kitchen, supply = routes(hotel)
    for wrong in ((service, kitchen), (service, service, supply), (service, kitchen, kitchen)):
        with pytest.raises(ValidationError):
            _settings(hotel, *wrong)
    good = service.model_dump()
    for changes in ({"title": None}, {"body": None}, {"author_ids": ids(hotel.author)}):
        with pytest.raises(ValidationError):
            MemoRoute.model_validate({**good, **changes})


async def test_cards_leave_each_other_alone(hotel: Hotel) -> None:
    """Сохранили банкеты — денежная записка, выплаты и цепочки прежние; сохранили выплаты или
    денежную — прежние банкеты. Ключ порядка от правки не меняется: он лежит в записках."""
    chains = payment.chains(hotel).model_copy(update={"payroll": payout.payroll(hotel)})
    others = (payment.route((payment.CHIEF, (hotel.boss,))), *payout.routes(hotel))
    await payment.set_up(
        hotel,
        memo_payout_routes_enabled=True,
        memo_routes=others,
        memo_execution_chains=chains,
    )
    await _save(hotel, hotel.author, _settings(hotel, calendar_shows_pending=True))
    saved = await config_of(hotel)
    assert saved.memo_routes[:3] == others and saved.memo_execution_chains == chains
    assert saved.memo_banquets.calendar_shows_pending
    assert saved.memo_banquets.standard_approver_id == hotel.boss.user_id
    keys = {route.kind: route.key for route in saved.memo_routes}
    renamed = routes(hotel)[1].model_copy(update={"title": "Повара на банкет"})
    await _save(hotel, hotel.author, _settings(hotel, routes(hotel)[0], renamed, routes(hotel)[2]))
    again = await config_of(hotel)
    assert {route.kind: route.key for route in again.memo_routes} == keys
    assert [route.title for route in again.memo_routes[3:]] == [
        TITLES[SERVICE],
        "Повара на банкет",
        TITLES[SUPPLY],
    ]

    def steps(*rows: ExecutionStep) -> tuple[memos_api.ExecutionStepInput, ...]:
        return tuple(memos_api.ExecutionStepInput(**row.model_dump()) for row in rows)

    with tenant_context(hotel.tenant_id):
        await memos_api.save_payout_routes(
            hotel.author, memos_api.PayoutRoutesInput(routes=(), payroll=steps(*chains.payroll))
        )
        await memos_api.save_payment_route(
            hotel.author,
            memos_api.PaymentRouteInput(
                steps=(MemoRouteStep(title="Главбух", people_ids=ids(hotel.boss)),),
                cash=steps(*chains.cash),
                invoice=steps(*chains.invoice),
            ),
        )
        async with session_scope() as session:
            actions = list(await session.scalars(select(StaffActionLog.action)))
    after = await config_of(hotel)
    assert after.memo_routes[1:] == again.memo_routes[3:]
    assert after.memo_banquets == again.memo_banquets
    assert actions.count(StaffAction.MEMO_ROUTES_SAVED) == 4


async def test_manager_does_not_put_himself(hotel: Hotel) -> None:
    """Ни на шаг подписи, ни утверждать стандарт; кто поставлен другим — остаётся. В порядки,
    которые он подписывает, того, кто ведёт банкеты, добавляет другой."""
    me = hotel.other_manager  # главный бухгалтер всех трёх порядков — поставил другой
    await configured(hotel)
    assert await _refused(hotel, me, _settings(hotel, standard_approver_id=me.user_id)) == NOT_SELF
    joined = _settings(hotel, author_ids=ids(hotel.author, hotel.senior))
    assert await _refused(hotel, me, joined) == (VALIDATION_ERROR_CODE, "own_route")
    await _save(hotel, hotel.author, joined)
    await _save(hotel, me, _settings(hotel, author_ids=ids(hotel.senior)))  # убрать — может

    service, kitchen, supply = routes(hotel)
    free = tuple(
        route.model_copy(update={"steps": route.steps[:2]}) for route in (service, kitchen, supply)
    )
    await configured(hotel, memo_routes=free)
    assert await _refused(hotel, me, _settings(hotel, free[0], free[1], supply)) == NOT_SELF
    # Вести банкеты, которых не подписывает, менеджер может сам.
    await _save(hotel, me, _settings(hotel, *free, author_ids=ids(hotel.author, me)))
    # Утверждающий, поставленный другим, правит остальное и остаётся.
    await configured(hotel, memo_routes=())
    alone = [
        route.model_copy(update={"steps": route.steps[:1]}) for route in (service, kitchen, supply)
    ]
    await _save(hotel, hotel.boss, _settings(hotel, *alone))
    assert (await config_of(hotel)).memo_banquets.standard_approver_id == hotel.boss.user_id


async def test_departed_people_are_named(hotel: Hotel) -> None:
    """Ушёл автор, подписант или утверждающий — карточка не сохраняется, пока его не заменят."""
    await configured(hotel)
    await deactivate_member(
        hotel.signer_a.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id
    )
    gone = (VALIDATION_ERROR_CODE, "not_a_member")
    service, kitchen, supply = routes(hotel)
    here = service.model_copy(update={"steps": service.steps[1:]})
    assert await _refused(hotel, hotel.author, _settings(hotel)) == gone
    for changes in (
        {"author_ids": ids(hotel.signer_a)},
        {"standard_approver_id": hotel.signer_a.user_id},
    ):
        wrong = _settings(hotel, here, kitchen, supply, **changes)
        assert await _refused(hotel, hotel.author, wrong) == gone
    await _save(hotel, hotel.author, _settings(hotel, here, kitchen, supply, author_ids=()))


@pytest.mark.parametrize(
    ("kind", "step"), [(SERVICE, "till"), (KITCHEN, "till"), (SUPPLY, "kassa")]
)
async def test_step_a_banquet_waits_for_stays(hotel: Hotel, kind: MemoRouteKind, step: str) -> None:
    """Касса впереди у записки банкета на подписи — шаг исполнения не удалить."""
    await banquet.set_up(hotel)
    memos = await banquet.created(hotel)
    await act(hotel, hotel.author, memos[kind], payment.SEND)
    chains = (await config_of(hotel)).memo_execution_chains
    document = {"document": "cash_order"}

    def rest(rows: tuple[ExecutionStep, ...]) -> tuple[memos_api.ExecutionStepInput, ...]:
        kept = [row for row in rows if row.key != step]
        found = [memos_api.ExecutionStepInput(**row.model_dump()) for row in kept]
        if len(kept) < len(rows):
            found[0] = memos_api.ExecutionStepInput(**{**kept[0].model_dump(), **document})
        return tuple(found)

    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as error:
        await memos_api.save_payout_routes(
            hotel.author, memos_api.PayoutRoutesInput(routes=(), payroll=rest(chains.payroll))
        )
        await memos_api.save_payment_route(
            hotel.author,
            memos_api.PaymentRouteInput(
                steps=(MemoRouteStep(title="Главбух", people_ids=ids(hotel.boss)),),
                cash=rest(chains.cash),
                invoice=rest(chains.invoice),
            ),
        )
    assert error.value.details == [{"field": step, "reason": "step_in_use", "count": 1}]
