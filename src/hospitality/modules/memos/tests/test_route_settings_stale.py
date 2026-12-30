"""Две открытые страницы «Порядков подписи» (spec 0117 §3, #1927): карточка сохраняется целиком,
поэтому страница, открытая до чужой правки, получает `stale` и добавленное другим не стирает."""

from __future__ import annotations

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import payment, payout
from hospitality.modules.memos.tests.conftest import Hotel
from hospitality.modules.memos.tests.payment import refusal
from hospitality.modules.memos.tests.test_payout_settings import _config, _item, _steps
from hospitality.platform.memo_routes_config import MemoRouteKind, MemoRouteStep
from hospitality.shared.errors import VALIDATION_ERROR_CODE
from hospitality.shared.tenancy import tenant_context

STALE = (VALIDATION_ERROR_CODE, "stale")


async def test_old_payout_page_does_not_drop_a_route_added_meanwhile(hotel: Hotel) -> None:
    await payout.set_up(hotel)
    seen = (payout.ROOMS, payout.FNB, "accrual", "till")
    rooms, fnb = (_item(route) for route in payout.routes(hotel))
    chain = _steps(*payout.payroll(hotel))
    added = _item(payout.routes(hotel)[0], key=None, title="Доплаты кухне")
    with tenant_context(hotel.tenant_id):
        new = memos_api.PayoutRoutesInput(routes=(rooms, fnb, added), payroll=chain, seen=seen)
        routes, _ = await memos_api.save_payout_routes(hotel.author, new)
    assert len(routes) == 3

    old = memos_api.PayoutRoutesInput(routes=(rooms,), payroll=chain, seen=seen)
    assert await refusal(hotel, memos_api.save_payout_routes(hotel.author, old)) == STALE
    config = await _config(hotel)
    assert [r.key for r in config.memo_routes if r.kind is MemoRouteKind.PAYOUT] == [
        route.key for route in routes
    ]
    # Обновил страницу — видит и чужой порядок, и правка проходит.
    fresh = old.model_copy(update={"seen": (*(route.key for route in routes), "accrual", "till")})
    with tenant_context(hotel.tenant_id):
        kept, _ = await memos_api.save_payout_routes(hotel.author, fresh)
    assert [route.key for route in kept] == [payout.ROOMS]
    # Страница видела порядок, которого уже нет, — тоже не та.
    gone = old.model_copy(update={"seen": seen})
    assert await refusal(hotel, memos_api.save_payout_routes(hotel.author, gone)) == STALE


async def test_old_payment_page_does_not_drop_a_step_added_meanwhile(hotel: Hotel) -> None:
    await payment.set_up(hotel)
    chains = payment.chains(hotel)
    seen = ("kassa", "report", "bank")
    steps = (MemoRouteStep(title=payment.CHIEF, people_ids=payment.ids(hotel.boss)),)
    extra = memos_api.ExecutionStepInput(title="Сверка", people_ids=payment.ids(hotel.senior))
    added = memos_api.PaymentRouteInput(
        steps=steps,
        cash=(*_steps(*chains.cash), extra),
        invoice=_steps(*chains.invoice),
        seen=seen,
    )
    with tenant_context(hotel.tenant_id):
        saved = await memos_api.save_payment_route(hotel.author, added)
    assert len(saved.cash) == 3

    old = added.model_copy(update={"cash": _steps(*chains.cash)})
    assert await refusal(hotel, memos_api.save_payment_route(hotel.author, old)) == STALE
    assert (await _config(hotel)).memo_execution_chains.cash == saved.cash
