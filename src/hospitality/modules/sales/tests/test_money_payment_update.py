"""Правка вехи и подпись распределения (spec 0107 §3, #1642): сумма, уменьшенная до
подтверждённого, закрывает веху и ставит шаг сразу; `null` в сумме или сроке — ошибка ввода,
а не 500; распределение несёт номер запроса и вид вехи для строки «П-{n} · Предоплата»."""

# ruff: noqa: F811

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import (  # noqa: F401  (фикстуры для pytest)
    Hotel,
    create,
    fake_redis,
    make_hotel,
    rooms_inquiry,
    signer,
)
from hospitality.modules.sales.tests.test_money import confirm, manual, part, payment
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis


def test_amount_and_due_date_are_not_erased_by_null() -> None:
    for field in ("amount", "due_date"):
        with pytest.raises(ValidationError):
            sales_api.PaymentUpdate.model_validate({field: None})
    assert sales_api.PaymentUpdate.model_validate({"invoice_number": None}).invoice_number is None


async def test_lowering_payment_to_confirmed_marks_the_step_now(
    hotel: Hotel, fake_redis: FakeRateLimitRedis
) -> None:
    read = await create(hotel, rooms_inquiry(20, client_id=None))
    staff = await signer(hotel, ["rooms:member"])
    with tenant_context(hotel.tenant_id):
        actor = await sales_api.load_sales_actor(staff)
        prepayment = await payment(actor, read.id, "100000")
        receipt = await sales_api.record_receipt(actor, manual("60000", inquiry_id=read.id))
        receipt = await sales_api.allocate_receipt(
            actor, receipt.id, [part(prepayment.id, "60000")]
        )
        [allocation] = receipt.allocations
        assert (allocation.inquiry_number, allocation.payment_kind) == (
            read.number,
            sales_api.PaymentKind.PREPAYMENT,
        )
        await confirm(staff, receipt)
        step = sales_api.MilestoneKey.PREPAYMENT_RECEIVED
        assert step not in {m.key for m in (await sales_api.get_inquiry(actor, read.id)).milestones}

        lowered = sales_api.PaymentUpdate(amount=Decimal("60000"))
        assert (await sales_api.update_payment(actor, prepayment.id, lowered)).closed
        assert step in {m.key for m in (await sales_api.get_inquiry(actor, read.id)).milestones}
