"""JSON-действия денег «Продаж» (spec 0107 §4, #1642): вехи, ссылка на оплату и возврат по ней
(spec 0100 §6, #1528), поступления, распределение и подтверждение оплаты человеком; зовут
`static/sales.js` и окно `static/memo_confirm.js`.

Канон — `sales_api.py`: CSRF-щит и отметка (`sales.action`), тело — схема границы модуля.
Полномочие проверяет модуль: видит, но не вправе — 403 ERR-SALES-006; распределено больше
поступления — 409 040, поступление «не наше» или «то же» — 041, возможный повтор без ответа —
042, подтверждённое не снимается — 043. «Подтвердить оплату» — окно подтверждения действия
под именем, тот же путь, что у закрытия месяца табеля (`timesheet_month_api.py`): `begin`
отдаёт вызов, `complete` принимает ключ устройства или пароль (ERR-AUTH-017, бюджет — 006).
Тем же окном на поступлении от ссылки — «Вернуть клиенту» и «Повторить возврат»: провайдер
деньги не вернул — ответ 200 `not_refunded`, веха возврата записана.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.sales import api as sales_api
from hospitality.shared.clientip import client_ip
from hospitality.staff_portal import browser, sales
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])

_OK: Final = {"ok": True}


class AllocationBody(sales_api.AllocationPart):
    """«Отнести к вехе…»: поступление, веха и сумма — одна часть за нажатие."""

    receipt_id: uuid.UUID


class OtherReceipt(BaseModel):
    """«Это то же поступление» / «Это другое»: второе поступление пары."""

    model_config = ConfigDict(extra="forbid")

    other_id: uuid.UUID


class ConfirmIntent(BaseModel):
    """Что подтверждает окно: неподтверждённые распределения одного поступления."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["confirm"] = "confirm"
    allocation_ids: tuple[uuid.UUID, ...] = Field(min_length=1, max_length=20)


class RefundIntent(sales_api.LinkRefundCreate):
    """«Вернуть клиенту» по ссылке: сумма и номер записки."""

    kind: Literal["refund"]


class RefundRetryIntent(sales_api.LinkRefundRetry):
    """«Повторить возврат»: веха возврата, который провайдер не подтвердил."""

    kind: Literal["refund_retry"]


Intent = Annotated[ConfirmIntent | RefundIntent | RefundRetryIntent, Field(discriminator="kind")]


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Intent


class CompleteBody(ConfirmAnswer):
    intent: Intent


def _parts(receipt_id: uuid.UUID, intent: ConfirmIntent) -> sales_api.AllocationConfirm:
    return sales_api.AllocationConfirm(
        receipt_id=receipt_id, allocation_ids=tuple(dict.fromkeys(intent.allocation_ids))
    )


def _answer(
    request: Request, body: ConfirmAnswer
) -> sales_api.PasskeyAnswer | sales_api.PasswordAnswer:
    if body.credential is not None:
        return sales_api.PasskeyAnswer(
            challenge_id=body.challenge_id, credential_json=body.credential
        )
    assert body.password is not None  # валидатор: ровно одно из двух
    return sales_api.PasswordAnswer(
        challenge_id=body.challenge_id,
        password=body.password,
        client_ip=client_ip(request),
        device_token=request.cookies.get(browser.STAFF_DEVICE_COOKIE),
    )


@router.post("/sales/inquiries/{inquiry_id}/payments", summary="Продажи: добавить веху оплаты")
async def add_sales_payment(
    request: Request, inquiry_id: uuid.UUID, body: sales_api.PaymentCreate
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.add_payment(actor, inquiry_id, body)
    return _OK


@router.post("/sales/payments/{payment_id}", summary="Продажи: поправить веху оплаты")
async def update_sales_payment(
    request: Request, payment_id: uuid.UUID, body: sales_api.PaymentUpdate
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.update_payment(actor, payment_id, body)
    return _OK


@router.post("/sales/payments/{payment_id}/waive", summary="Продажи: продолжить без полной оплаты")
async def waive_sales_payment(
    request: Request, payment_id: uuid.UUID, body: sales_api.PaymentWaiver
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.continue_without_full_payment(actor, payment_id, body)
    return _OK


@router.post(
    "/sales/payments/{payment_id}/link", summary="Продажи: ссылка на оплату вехи (spec 0100 §6)"
)
async def issue_sales_payment_link(request: Request, payment_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.issue_payment_link(actor, payment_id)
    return _OK


@router.post("/sales/payment-links/{link_id}/revoke", summary="Продажи: отозвать ссылку на оплату")
async def revoke_sales_payment_link(request: Request, link_id: uuid.UUID) -> dict[str, bool]:
    """Провайдер не отозвал — тоже 200: карточка скажет, что ссылка ещё действует."""
    _, _, actor = await sales.action(request)
    await sales_api.revoke_payment_link(actor, link_id)
    return _OK


@router.post("/sales/receipts", summary="Продажи: добавить поступление рукой (spec 0107 §6)")
async def record_sales_receipt(request: Request, body: sales_api.ReceiptCreate) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.record_receipt(actor, body)
    return _OK


@router.post("/sales/allocations", summary="Продажи: отнести поступление к вехе")
async def allocate_sales_receipt(request: Request, body: AllocationBody) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    part = sales_api.AllocationPart(payment_id=body.payment_id, amount=body.amount)
    await sales_api.allocate_receipt(actor, body.receipt_id, [part])
    return _OK


@router.post(
    "/sales/allocations/{allocation_id}/remove",
    summary="Продажи: снять неподтверждённое распределение",
)
async def remove_sales_allocation(request: Request, allocation_id: uuid.UUID) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.remove_allocation(actor, allocation_id)
    return _OK


@router.post("/sales/receipts/{receipt_id}/foreign", summary="Продажи: «Не наша оплата»")
async def mark_sales_receipt_foreign(
    request: Request, receipt_id: uuid.UUID, body: sales_api.ForeignMark
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.mark_receipt_foreign(actor, receipt_id, body)
    return _OK


@router.post("/sales/receipts/{receipt_id}/same", summary="Продажи: «Это то же поступление»")
async def link_sales_receipt(
    request: Request, receipt_id: uuid.UUID, body: OtherReceipt
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.link_same_receipt(actor, receipt_id, body.other_id)
    return _OK


@router.post("/sales/receipts/{receipt_id}/different", summary="Продажи: «Это другое»")
async def mark_sales_receipts_different(
    request: Request, receipt_id: uuid.UUID, body: OtherReceipt
) -> dict[str, bool]:
    _, _, actor = await sales.action(request)
    await sales_api.mark_receipts_different(actor, receipt_id, body.other_id)
    return _OK


@router.post(
    "/sales/receipts/{receipt_id}/begin",
    summary="Продажи: подтвердить оплату или вернуть по ссылке — окно подтверждения",
)
async def begin_confirm_sales_payment(
    request: Request, receipt_id: uuid.UUID, body: BeginBody
) -> dict[str, str | None]:
    staff, _, _ = await sales.action(request)
    if isinstance(body.intent, ConfirmIntent):
        started = await sales_api.begin_confirm_allocation(staff, _parts(receipt_id, body.intent))
    else:
        started = await sales_api.begin_link_refund(staff, receipt_id, body.intent)
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post(
    "/sales/receipts/{receipt_id}/complete",
    summary="Продажи: подтвердить оплату или вернуть по ссылке — ключ устройства или пароль",
)
async def complete_confirm_sales_payment(
    request: Request, receipt_id: uuid.UUID, body: CompleteBody
) -> dict[str, str]:
    staff, _, _ = await sales.action(request)
    answer = _answer(request, body)
    if isinstance(body.intent, ConfirmIntent):
        await sales_api.confirm_allocation(staff, _parts(receipt_id, body.intent), answer)
        return {"status": "confirmed"}
    result = await sales_api.refund_by_link(staff, receipt_id, body.intent, answer)
    return {"status": "refunded" if result.refunded else "not_refunded"}
