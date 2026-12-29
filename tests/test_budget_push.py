"""Пуши «Бюджетов» в рассылке воркера (spec 0093 §5; PR 4 серии #1317): доходит до телефонов
тех, кого назвал модуль, один раз; сбой службы пуша — повтор следующим проходом; никто не
подписан — отметка без отправки."""

# ruff: noqa: F811

from __future__ import annotations

import json

from hospitality.integrations.web_push import FakeWebPushAdapter
from hospitality.modules.budgets import api as budgets_api
from hospitality.modules.budgets.tests.conftest import (  # noqa: F401  (фикстуры отеля)
    Hotel,
    draft_purchase,
    frozen_now,
    hotel,
    send,
    set_limit,
)
from hospitality.shared.ports.web_push import PushOutcome
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import push_sweep
from tests.test_push_sweep import _phone, fake_push  # noqa: F401  (фикстура и телефон)

SLUG = "hotel-budgets"


def _sent(fake: FakeWebPushAdapter, endpoint: str) -> list[dict[str, str]]:
    return [json.loads(push.payload) for push in fake.sent if push.endpoint == endpoint]


async def test_threshold_and_overrun_reach_their_phones_once(
    hotel: Hotel, fake_push: FakeWebPushAdapter
) -> None:
    owner = await _phone(hotel.tenant_id, hotel.owner.user_id, "owner")
    stranger = await _phone(hotel.tenant_id, hotel.other_owner.user_id, "stranger")
    viewer = await _phone(hotel.tenant_id, hotel.viewer.user_id, "viewer")
    controller = await _phone(hotel.tenant_id, hotel.controller.user_id, "controller")
    await set_limit(hotel, hotel.kitchen, "100")
    await send(hotel, await draft_purchase(hotel, "150"))

    for _ in range(2):  # второй проход молчит
        await push_sweep.run_push_sweep()

    base = f"/staff/{SLUG}/budgets"
    exhausted = {
        "title": "Бюджеты",
        "body": "Лимит подразделения исчерпан",
        "url": f"{base}/departments/{hotel.kitchen}",
        "tag": f"budget-{hotel.kitchen}",
    }
    assert _sent(fake_push, owner) == [exhausted]
    [threshold, overrun] = _sent(fake_push, controller)
    assert threshold == exhausted
    assert (overrun["body"], overrun["url"]) == (
        "Закупка сверх лимита ждёт решения",
        f"{base}/purchases",
    )
    assert _sent(fake_push, stranger) == _sent(fake_push, viewer) == []


async def test_failed_delivery_is_retried(hotel: Hotel, fake_push: FakeWebPushAdapter) -> None:
    owner = await _phone(hotel.tenant_id, hotel.owner.user_id, "owner")
    fake_push.set_outcome(owner, PushOutcome.FAILED)
    await set_limit(hotel, hotel.kitchen, "100")
    await send(hotel, await draft_purchase(hotel, "85"))
    await push_sweep.run_push_sweep()
    with tenant_context(hotel.tenant_id):
        assert len(await budgets_api.pushes_due()) == 1

    fake_push.set_outcome(owner, PushOutcome.DELIVERED)
    await push_sweep.run_push_sweep()

    assert _sent(fake_push, owner)[-1]["body"] == "Бюджет подразделения подходит к концу"
    with tenant_context(hotel.tenant_id):
        assert await budgets_api.pushes_due() == []


async def test_nobody_subscribed_is_not_kept_forever(
    hotel: Hotel, fake_push: FakeWebPushAdapter
) -> None:
    await set_limit(hotel, hotel.kitchen, "100")
    await send(hotel, await draft_purchase(hotel, "85"))

    await push_sweep.run_push_sweep()

    assert fake_push.sent == []
    with tenant_context(hotel.tenant_id):
        assert await budgets_api.pushes_due() == []
